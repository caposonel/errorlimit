from __future__ import annotations

import subprocess
from pathlib import Path

from lib.bash_rules import is_artifact
from lib.core import git, now_iso, read_json, sha256_text

KEEP = 20
PIPELINE_PATHSPEC = (".", ":(exclude)PROGRESS.md", ":(exclude)features.json",
                     ":(exclude).errorlimit/state.json")
DOCUMENTS = (".md", ".txt", ".rst")


def work_fingerprint(root: Path) -> str:
    head = git(root, "rev-parse", "HEAD").stdout.strip()
    diff = git(root, "diff", *(["HEAD"] if head else []), "--", *PIPELINE_PATHSPEC).stdout
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "--", *PIPELINE_PATHSPEC).stdout
    untracked = "\n".join(p for p in untracked.splitlines() if not is_artifact(p))
    return sha256_text(head + "\n" + diff + "\n" + untracked)[:16]


def record(state: dict, session_id: object) -> dict:
    sessions = state.setdefault("sessions", {})
    sid = str(session_id or "unknown")
    sessions[sid] = sessions.pop(sid, None) or {"edited": []}
    for old in list(sessions)[:-KEEP]:
        del sessions[old]
    return sessions[sid]


def begin(root: Path, state: dict, session_id: object) -> None:
    from lib.review import work_tree
    rec = record(state, session_id)
    rec.update({"tree": work_tree(root), "edited": [], "blobs": {}, "inherited": _last_failures(root, state)})
    rec.pop("background", None)
    rec.pop("told", None)
    rec.pop("inherited_told", None)


def _last_failures(root: Path, state: dict) -> list[str]:
    last = state.get("last_verification") if isinstance(state.get("last_verification"), dict) else {}
    path = last.get("record") or last.get("record_path")
    data = read_json(root / str(path), {}) if path and last.get("ok") is False else {}
    return [str(f) for f in data.get("failures") or []] if isinstance(data, dict) else []


def inherited(state: dict, session_id: object, result: dict | None, mine: set[str]) -> str | None:
    """"once" the first time every failure was already failing when this session started and names no file it
    changed, "told" after that; None when any failure is new or names a file the session changed."""
    lines = [str(f) for f in (result or {}).get("failures") or []]
    rec = record(state, session_id)
    if not lines or not set(lines) <= set(rec.get("inherited") or []) or any(f in x for f in mine for x in lines):
        return None
    sig = sha256_text("\n".join(sorted(lines)))[:16]
    if rec.get("inherited_told") == sig:
        return "told"
    rec["inherited_told"] = sig
    return "once"


def edited(state: dict, session_id: object, rel: str, blob: str | None = None) -> None:
    if rel and not (rel.startswith(".errorlimit/") or Path(rel).is_absolute()):
        rec = record(state, session_id)
        files = rec.setdefault("edited", [])
        if rel not in files:
            files.append(rel)
        if blob:
            rec.setdefault("blobs", {})[rel] = blob


def shell_changed(state: dict, session_id: object, changes: list[tuple[str, str, str]]) -> None:
    sid = str(session_id or "unknown")
    others = {(rel, blob) for s, r in (state.get("sessions") or {}).items() if s != sid
              for rel, blob in (r.get("blobs") or {}).items()}
    for rel, _, now in changes:
        if (rel, now) not in others:
            edited(state, session_id, rel, now)


def background(state: dict, session_id: object) -> None:
    record(state, session_id).setdefault("background", now_iso())


def _diff(root: Path, old: str, new: str) -> dict[str, str] | None:
    proc = git(root, "diff", "--raw", "-z", "--no-renames", "--no-abbrev", "--relative", old, new)
    if proc.returncode != 0:
        return None
    out = proc.stdout.split("\0")
    return {out[i + 1]: meta.split()[3] for i, meta in enumerate(out[:-1]) if meta.startswith(":")}


def _owned(rec: dict, state: dict) -> set[str]:
    since = str(rec.get("background") or "")
    promoted = {f for p in state.get("promotions") or [] if since and isinstance(p, dict)
                and str(p.get("at") or "") >= since for f in p.get("files") or []}
    return set(rec.get("edited") or []) | promoted


def since_start(root: Path, state: dict, session_id: object) -> tuple[set[str] | None, list[str], list[str]]:
    from lib.review import work_tree
    sid = str(session_id or "unknown")
    sessions = state.get("sessions") or {}
    rec = sessions.get(sid) or {}
    mine = _owned(rec, state)
    now = work_tree(root) if rec.get("tree") else None
    changed = _diff(root, rec["tree"], now) if now else None
    if changed is None:
        return None, [], sorted(mine)
    blobs = rec.get("blobs") or {}
    others = {(f, b) for s, r in sessions.items() if s != sid for f, b in (r.get("blobs") or {}).items()}
    owned = {f for s, r in sessions.items() if s != sid for f in _owned(r, state)}

    def last_theirs(f: str, blob: str) -> bool:
        return blobs.get(f) != blob and (f, blob) in others

    theirs = {f for f, b in changed.items() if (f in owned and f not in mine) or (f in mine and last_theirs(f, b))}
    mine |= set() if theirs else set(changed)
    checked = state.get("checked_tree")
    unchecked = _diff(root, checked, now) if checked else None
    unchecked = changed if unchecked is None else unchecked
    return set(changed), sorted(theirs), sorted(f for f, b in unchecked.items() if f in mine and not last_theirs(f, b))


def documents_only(root: Path, own: list[str], test_dirs: list[str]) -> list[str]:
    if not own or any(Path(f).suffix.lower() not in DOCUMENTS for f in own):
        return []
    from lib.test_parsers import TEST_FILE_SUFFIXES
    names = {Path(f).name for f in own}
    for base in dict.fromkeys(test_dirs):
        for file in (root / base).rglob("*") if (root / base).is_dir() else ():
            if file.suffix in TEST_FILE_SUFFIXES and file.is_file():
                text = file.read_text(encoding="utf-8", errors="replace")
                if any(name in text for name in names):
                    return []
    return list(own)


def own_key(root: Path, own: list[str] | None, fp: str) -> str:
    if own is None:
        return fp
    here = [f for f in own if (root / f).is_file()]
    ids = subprocess.run(["git", "hash-object", "--stdin-paths"], cwd=str(root), input="\n".join(here), capture_output=True,
                         text=True, encoding="utf-8").stdout.split() if here else []
    if len(ids) != len(here):
        return ""
    return sha256_text("\n".join([f"{f} {b}" for f, b in zip(here, ids)] + sorted(set(own) - set(here))))[:16]


def told(state: dict, session_id: object, key: str) -> dict | None:
    last = ((state.get("sessions") or {}).get(str(session_id or "unknown")) or {}).get("told")
    passed = bool((state.get("last_verification") or {}).get("ok"))
    return last if isinstance(last, dict) and key and last.get("key") == key and not passed else None


def tell(state: dict, session_id: object, key: str, result: dict | None, reason: str | None,
         old: str | None = None) -> str | None:
    rec = record(state, session_id)
    before = rec.pop("told", None) or {}
    if not reason or not result:
        return reason
    names = [str(f.get("name") or f.get("id") or f) if isinstance(f, dict) else str(f) for f in result.get("failures") or []]
    summary = str(result.get("summary") or "")
    sig = sha256_text(summary + "\n" + "\n".join(names))[:16]
    again = before.get("sig") == sig
    rec["told"] = {"key": key, "sig": sig, "at": now_iso(), "n": int(before.get("n") or 0) + 1 if again else 1,
                   "summary": summary[:300], "inherited": bool(old)}
    if old == "told":
        return None
    if old == "once":
        return (f"This failure was already there before this session changed anything and names no file it changed, "
                f"so it is sent back this once; later stops in this session only record it. {reason}")
    return (f"Same failure as at {before.get('at')} ({rec['told']['n']} times now); this session's files changed since "
            f"and it still fails. {reason}") if again else reason


def note(files: list[str]) -> str:
    names = ", ".join(files[:5]) + (f" and {len(files) - 5} more" if len(files) > 5 else "")
    return (f"Another session in this folder edited {names} since this one started; if the failure is in those "
            "files, leave them to that session and say so. ")
