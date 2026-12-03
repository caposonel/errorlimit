from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from lib.core import (STATE_DIR, CliError, _append_jsonl, atomic_write, git, load_state, log_event, now_iso, output,
                      resolve_root, save_state, sha256_file)

RETIRED = "retired"
_HIDDEN_HEADER = re.compile(r"^\s*(?:#|//|/\*|--)\s*hidden\s*:\s*true\b", re.I | re.M)
_HIDDEN_IMPORT = re.compile(r"^\s*(?:from|import)\s+tests\.hidden\b|^\s*from\s+\.hidden\b|tests/hidden|"
                            r"require\([^)]*hidden|from\s+['\"][^'\"]*hidden[^'\"]*['\"]", re.M)
_PY_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")


def load_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        pass
    return rows


def _reject_reason(text: str, hidden: bool, dest: Path, src: Path):
    if "\x00" in text:
        return "binary file"
    if not hidden and _HIDDEN_IMPORT.search(text):
        return "visible test imports or reads tests/hidden"
    if dest.exists():
        return "destination exists; promoted tests are never overwritten (stage it under another file name)"
    if src.suffix == ".py" and "test" in src.name.lower() and not any(_PY_DEF.match(line) for line in text.splitlines()):
        return "no test definitions found"


def promote_tests(root: Path, from_dir: Path) -> dict:
    root = Path(root).resolve()
    src = (root / from_dir).resolve()
    result = {"promoted": [], "hidden": [], "rejected": []}
    if not src.is_dir():
        result["rejected"].append(f"{from_dir}: not a directory")
        return result
    hashes = {}
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        if f.name.startswith(".") or "__pycache__" in rel.parts or f.name.lower().startswith("readme"):
            continue
        text = f.read_text(encoding="utf-8-sig", errors="replace")
        hidden = "hidden" in rel.parts[:-1] or bool(_HIDDEN_HEADER.search("\n".join(text.splitlines()[:10])))
        inner = Path(*[p for p in rel.parts if p != "hidden"]) if hidden else rel
        dest = root / "tests" / ("hidden" if hidden else "") / inner
        reason = _reject_reason(text, hidden, dest, f)
        if reason:
            result["rejected"].append(f"{rel.as_posix()}: {reason}")
            continue
        drel = dest.relative_to(root).as_posix()
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(dest, text)
        f.unlink()
        (result["hidden"] if hidden else result["promoted"]).append(drel)
        hashes[drel] = hashlib.sha256(dest.read_bytes()).hexdigest()
    if hashes:
        now = now_iso()
        state = load_state(root)
        kept = [p for p in state.get("promoted_tests") or [] if isinstance(p, dict) and p.get("path") not in hashes]
        state["promoted_tests"] = kept + [{"path": p, "sha256": h, "at": now} for p, h in sorted(hashes.items())]
        save_state(root, state)
        journal = root / STATE_DIR / "promotions.jsonl"
        lines = "".join(json.dumps({"path": p, "sha256": h, "at": now, "from": str(src)}) + "\n" for p, h in sorted(hashes.items()))
        atomic_write(journal, (journal.read_text(encoding="utf-8-sig") if journal.exists() else "") + lines)
        log_event(root, "promote-tests", promoted=result["promoted"], hidden=result["hidden"], rejected=result["rejected"])
    return result


def recycle(paths: list[Path]) -> list[Path]:
    if not paths or os.name != "nt":
        return []
    import ctypes
    from ctypes import wintypes

    class _Op(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_uint16), ("aborted", wintypes.BOOL),
                    ("mappings", ctypes.c_void_p), ("title", wintypes.LPCWSTR)]

    names = ctypes.create_unicode_buffer("\0".join(str(p) for p in paths) + "\0")
    op = _Op(None, 3, ctypes.cast(names, wintypes.LPCWSTR), None, 0x4 | 0x10 | 0x40 | 0x400, False, None, None)
    ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    return [p for p in paths if not p.exists()]


def undo_promotion(root: Path, at: str, reason: str) -> list[str]:
    if not reason:
        raise CliError("`promote-tests --undo` requires --reason: why this promotion comes back out, logged")
    journal = root / STATE_DIR / "promotions.jsonl"
    recs = [r for r in load_jsonl(journal) if isinstance(r, dict) and r.get("path")]
    runs: dict[str, list[int]] = {}
    for n, r in enumerate(recs):
        if r.get("sha256") != RETIRED and "undone" not in r and Path(str(r.get("from") or "")).is_absolute():
            runs.setdefault(str(r.get("at")), []).append(n)
    at = max(runs) if at == "last" and runs else at
    if at not in runs:
        known = "; ".join(f"{t} ({len(v)} file{'' if len(v) == 1 else 's'})" for t, v in sorted(runs.items())[-5:])
        raise CliError(f"{at}: not a promotion recorded in {STATE_DIR}/promotions.jsonl. Latest: {known or 'none'}")
    lines = []
    for n in runs[at]:
        rel = str(recs[n]["path"])
        path, now = root / rel, sha256_file(root / rel)
        why = ("promoted, retired or accepted again since" if any(r["path"] == rel for r in recs[n + 1:])
               else "already gone" if now is None
               else "changed since it was promoted" if now != recs[n].get("sha256") else "")
        if why:
            lines.append(f"left: {rel}: {why}")
            continue
        head = git(root, "rev-parse", "--verify", "-q", f"HEAD:{rel}").stdout.strip()
        was_retired = [r.get("sha256") for r in recs[:n] if r["path"] == rel][-1:] == [RETIRED]
        restore = bool(head) and not was_retired and head != git(root, "hash-object", "--", rel).stdout.strip()
        if not recycle([path]):
            lines.append(f"left: {rel}: it could not be sent to the Recycle Bin")
            continue
        if restore and git(root, "checkout", "HEAD", "--", rel).returncode != 0:
            raise CliError(f"{rel} is in the Recycle Bin but its committed version could not be restored; run "
                           f"`git checkout HEAD -- {rel}`")
        if not _append_jsonl(journal, {"path": rel, "sha256": sha256_file(path) or RETIRED, "at": now_iso(), "undone": at}):
            raise CliError(f"{STATE_DIR}/promotions.jsonl could not be written after {rel} went to the Recycle Bin; "
                           "the Stop check will name it until the owner accepts it")
        lines.append(f"restored to its committed version: {rel} (the promoted copy is in the Recycle Bin)" if restore
                     else f"removed: {rel} (in the Recycle Bin)")
    if any(not ln.startswith("left: ") for ln in lines):
        log_event(root, "promotion_undone", promotion=at, reason=reason, files=lines)
    return lines


def cmd_promote(args: Any) -> int:
    if bool(args.undo) == bool(args.from_dir):
        print("error: promote-tests takes --from <staging directory>, or --undo <time|last> with --reason", file=sys.stderr)
        return 2
    root = resolve_root(args)
    if args.undo:
        lines = undo_promotion(root, args.undo, str(args.reason or "").strip())
        output(args, {"undone": args.undo, "files": lines}, "\n".join(lines))
        return 0 if any(not ln.startswith("left: ") for ln in lines) else 1
    res = promote_tests(root, Path(args.from_dir))
    lines = [f"promoted: {', '.join(res['promoted']) or 'none'}", f"hidden: {', '.join(res['hidden']) or 'none'}"]
    output(args, res, "\n".join(lines + [f"rejected: {r}" for r in res["rejected"]]))
    return 1 if res["rejected"] else 0
