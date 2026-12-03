from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

CHECKED = (".claude/settings.json", ".errorlimit/config.json", ".errorlimit/state.json",
           ".errorlimit/last_verification.md")
SETTINGS = (".claude/settings.local.json", ".claude/settings.json")
LIST = ".errorlimit/written.sha"
LOCK = ".errorlimit/written.sha.lock"
LOCK_WAIT = 15.0
PENDING = ".errorlimit/accept-at-owner"
LOST = "!"
NESTED_ENV = "ERRORLIMIT_NESTED"
NOT_A_FILE = b"\0not a file"
NOT_HERE = ("This session accepts nothing and repairs nothing, because the owner has not written in it: "
            "stop and report it. The session that started this one settles it with its next command; with no "
            "such session, the next session the owner writes in does.")
_BOM = b"\xef\xbb\xbf"
_HEX16 = re.compile(r"[0-9a-f]{16}")

Record = tuple[dict[str, set[str]], set[str]]


def fingerprint(data: bytes) -> str:
    data = data.replace(b"\r\n", b"\n")
    return hashlib.sha256(data[3:] if data.startswith(_BOM) else data).hexdigest()[:16]


def _checked(path: Path) -> tuple[Path, str] | None:
    parent = path.parent
    nested = parent.name in (".errorlimit", ".claude")
    root = parent.parent if nested else parent
    name = f"{parent.name}/{path.name}" if nested else path.name
    if name in CHECKED and (root / ".errorlimit").is_dir():
        return root, name
    return None


def _retry(op, *args):
    for attempt in range(20):
        try:
            return op(*args)
        except PermissionError:
            if attempt == 19:
                raise
            time.sleep(0.05)


def _read(path: Path) -> bytes | None:
    if path.is_dir():
        return NOT_A_FILE
    try:
        return _retry(path.read_bytes)
    except FileNotFoundError:
        return None


def recorded(root: Path) -> Record | None:
    try:
        text = _retry((root / LIST).read_bytes).decode("utf-8", "replace")
    except FileNotFoundError:
        return None
    prints: dict[str, set[str]] = {}
    tainted: set[str] = set()
    for line in text.splitlines():
        fp, _, name = line.partition(" ")
        if fp == LOST:
            return None
        if name not in CHECKED:
            continue
        if fp == "-":
            tainted.add(name)
        elif _HEX16.fullmatch(fp):
            prints.setdefault(name, set()).add(fp)
            tainted.discard(name)
    return prints, tainted


def _try_lock(fh) -> bool:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EDEADLOCK):
                raise
            return False
        return True
    import fcntl
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(fh) -> None:
    if os.name == "nt":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh, fcntl.LOCK_UN)


@contextmanager
def _locked(root: Path) -> Iterator[None]:
    with open(root / LOCK, "ab") as fh:
        deadline = time.monotonic() + LOCK_WAIT
        while not _try_lock(fh):
            if time.monotonic() > deadline:
                raise TimeoutError(f"{LOCK} held by another process for more than {LOCK_WAIT:g} s")
            time.sleep(0.01)
        try:
            yield
        finally:
            _unlock(fh)


def _append(root: Path, line: str) -> None:
    with open(root / LIST, "ab") as fh:
        fh.write(line.encode("utf-8"))


def _clean(name: str, data: bytes | None, rec: Record) -> bool:
    prints, tainted = rec
    if data is None:
        return name not in prints
    return fingerprint(data) in prints.get(name, set()) and name not in tainted


def _record(root: Path, name: str, text: str) -> None:
    data = _read(root / name)
    rec = recorded(root)
    if rec is None:
        _append(root, f"{LOST} lost\n")
    elif _clean(name, data, rec):
        _append(root, f"{fingerprint(text.encode('utf-8'))} {name}\n")
    else:
        _append(root, f"- {name}\n")


def _replace(tmp: str | Path, dest: Path) -> None:
    _retry(os.replace, tmp, dest)


def finish_write(tmp: str, path: Path, text: str) -> None:
    path = Path(path)
    found = _checked(path)
    if found is None:
        _replace(tmp, path)
        return
    with _locked(found[0]):
        _record(found[0], found[1], text)
        _replace(tmp, path)


def _scan(root: Path) -> tuple[list[str] | None, dict[str, bytes | None], Record | None]:
    datas = {name: _read(root / name) for name in CHECKED}
    rec = recorded(root)
    if rec is None:
        return None, datas, rec
    return [name for name, data in datas.items() if not _clean(name, data, rec)], datas, rec


def findings(root: Path) -> list[str]:
    found = _scan(root)[0]
    if found != []:
        found = _scan(root)[0]
    return [LIST] if found is None else found


def _pending(root: Path, session_id: object) -> Path:
    return root / PENDING / hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:16]


def defer(root: Path, session_id: object) -> None:
    path = _pending(root, session_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")


def accept_at_owner(root: Path, session_id: object) -> list[str] | None:
    path = _pending(root, session_id)
    if not path.is_file():
        return None
    path.unlink()
    return baseline(root)


def forget(root: Path, session_id: object) -> None:
    _pending(root, session_id).unlink(missing_ok=True)


def last_commit(root: Path, name: str) -> str:
    proc = subprocess.run(["git", "log", "-1", "--date=format:%Y-%m-%d %H:%M", "--format=%h|%ad|%s", "--", name],
                          cwd=str(root), capture_output=True, timeout=60)
    line = proc.stdout.decode("utf-8", "replace").strip() if proc.returncode == 0 else ""
    if not line:
        return f"{name}: no commit has changed it"
    short, when, subject = line.split("|", 2)
    shown = subprocess.run(["git", "show", f"{short}:{name}"], cwd=str(root), capture_output=True, timeout=60)
    data = _read(root / name)
    same = shown.returncode == 0 and data is not None and fingerprint(shown.stdout) == fingerprint(data)
    return (f"{name}: last changed by commit {short} at {when}, \"{subject}\"; the file "
            f"{'matches' if same else 'differs from'} that commit")


def reason(found: list[str], root: Path | None = None) -> str | None:
    if not found:
        return None
    if found[0] == LIST:
        return (f"errorlimit's record of its own writes ({LIST}) is missing, so no protected file can be vouched "
                f"for (rule: protected paths). {NOT_HERE}")
    commits = f" What git shows: {'; '.join(last_commit(root, n) for n in found)}." if root else ""
    return (f"protected files changed or deleted by something other than errorlimit: {', '.join(found)} (rule: "
            f"protected paths). {NOT_HERE}{commits}")


def snapshot(root: Path) -> dict:
    datas = {name: _read(root / name) for name in CHECKED}
    return {"found": findings(root), "files": {n: None if d is None else d.decode("latin-1") for n, d in datas.items()}}


def settle(root: Path, before: dict | None = None, accept: bool = True) -> tuple[list[str], list[str], list[str]]:
    before = before or {}
    put_back = list(before.get("restored") or [])
    found = findings(root)
    if not found:
        return put_back, [], []
    known, outside = before.get("files") or {}, set(before.get("found") or [])
    head = _head_versions(root) if known else {}
    for name in (known if found == [LIST] else found):
        if name not in known or outside & {name, LIST}:
            continue
        was = None if known[name] is None else known[name].encode("latin-1")
        now = _read(root / name)
        if now in (was, NOT_A_FILE) or was == NOT_A_FILE:
            continue
        if now is not None and name in head and fingerprint(head[name]) == fingerprint(now):
            continue
        if was is None:
            _retry((root / name).unlink)
        else:
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            _retry((root / name).write_bytes, was)
        put_back.append(name)
    if accept:
        baseline(root)
    left = findings(root)
    accepted = [n for n in found if n not in put_back and n not in left] if accept else []
    return put_back, accepted, left


def accepts(root: Path, session_id: object) -> bool:
    return not os.environ.get(NESTED_ENV) and not _pending(root, session_id).is_file()


def settled(root: Path, before: dict | None = None, session_id: object = None) -> tuple[str | None, str | None]:
    here = accepts(root, session_id)
    put_back, accepted, left = settle(root, before, here)
    gone = left if here else []

    def it(names: list[str]) -> str:
        return "it" if len(names) == 1 else "them"

    act = []
    if put_back:
        act.append(f"this command changed {', '.join(put_back)}, which only errorlimit writes (rule: protected "
                   f"paths); errorlimit put {it(put_back)} back as before the command. Change {it(put_back)} through "
                   "the errorlimit CLI only.")
    if gone:
        act.append(f"{', '.join(gone)} {'is' if len(gone) == 1 else 'are'} gone (rule: protected paths). Put "
                   f"{it(gone)} back yourself: `git checkout HEAD -- {' '.join(gone)}`.")
    if left and not here:
        act.append(reason(left, root))
    say = None
    if accepted:
        files = [n for n in accepted if n != LIST]
        say = ("errorlimit: " + (f"its record of its own writes ({LIST}) was missing and was rebuilt from the files "
                                 "as they are now. " if LIST in accepted else "")
               + (f"{', '.join(files)} changed outside this session's commands and {'is' if len(files) == 1 else 'are'} "
                  f"accepted, as a new session accepts {it(files)}. What git shows: "
                  f"{'; '.join(last_commit(root, n) for n in files)}. " if files else "")
               + "Say so in one line in your reply; nothing else is owed.")
    return " ".join(act) or None, say


def _settings(path: Path) -> dict:
    try:
        data = json.loads(_retry(path.read_bytes).decode("utf-8-sig"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def hooks_off(root: Path, home: Path | None = None) -> str | None:
    home = Path.home() if home is None else home
    sources = [(name, _settings(root / name)) for name in SETTINGS]
    sources.append(("~/.claude/settings.json", _settings(home / ".claude" / "settings.json")))
    off = next(([f"`disableAllHooks` in {name}"] if data["disableAllHooks"] else []
                for name, data in sources if isinstance(data.get("disableAllHooks"), bool)), [])
    plugins: dict[str, tuple[str, bool]] = {}
    for name, data in sources:
        enabled = data.get("enabledPlugins")
        for pid, on in (enabled.items() if isinstance(enabled, dict) else ()):
            if pid.startswith("errorlimit@") and isinstance(on, bool):
                plugins.setdefault(pid, (name, on))
    if plugins and not any(on for _, on in plugins.values()):
        off += [f"`enabledPlugins` {pid} false in {name}" for pid, (name, _) in plugins.items()]
    if not off:
        return None
    return (f"errorlimit: Claude Code settings would switch errorlimit off: {'; '.join(off)} (errorlimit's checks run "
            "as hooks). If a step of this session did that and the owner's own message did not call for it, change it "
            "back yourself now; either way say in one line in your reply that errorlimit is off there, and why.")


def _head_versions(root: Path) -> dict[str, bytes]:
    proc = subprocess.run(["git", "cat-file", "--batch"], cwd=str(root), capture_output=True, timeout=60,
                          input="".join(f"HEAD:{n}\n" for n in CHECKED).encode("utf-8"))
    out: dict[str, bytes] = {}
    if proc.returncode != 0:
        return out
    data, pos = proc.stdout, 0
    for name in CHECKED:
        end = data.index(b"\n", pos)
        header = data[pos:end].split()
        pos = end + 1
        if len(header) == 3:
            size = int(header[2])
            if header[1] == b"blob":
                out[name] = data[pos:pos + size]
            pos += size + 1
    return out


def baseline(root: Path) -> list[str]:
    with _locked(root):
        found, datas, _ = _scan(root)
        lines = [f"{fingerprint(d)} {n}\n" for n, d in _head_versions(root).items()]
        lines += [f"{fingerprint(d)} {n}\n" for n, d in datas.items() if d is not None]
        tmp = root / (LIST + ".tmp")
        tmp.write_text("".join(lines), encoding="utf-8", newline="")
        _replace(tmp, root / LIST)
    return [LIST] if found is None else found
