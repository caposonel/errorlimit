from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

CHECKED = ("features.json", ".claude/settings.json", ".errorlimit/config.json", ".errorlimit/state.json",
           ".errorlimit/last_verification.md")
PROGRESS = "PROGRESS.md"
SETTINGS = (".claude/settings.local.json", ".claude/settings.json")
LIST = ".errorlimit/written.sha"
LOCK = ".errorlimit/written.sha.lock"
LOCK_WAIT = 15.0
LOST = "!"
NESTED_ENV = "ERRORLIMIT_NESTED"
NOT_A_FILE = b"\0not a file"
_BOM = b"\xef\xbb\xbf"
_HEX16 = re.compile(r"[0-9a-f]{16}")

Record = tuple[dict[str, set[str]], set[str]]


def owner_claude(args: str, before: str = "") -> str:
    if os.name == "nt":
        return f"& {{ $env:{NESTED_ENV} = '1'; {before}claude {args}; Remove-Item Env:{NESTED_ENV} }}"
    return f"{before}{NESTED_ENV}=1 claude {args}"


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


def _found(root: Path) -> list[str] | None:
    found = _scan(root)[0]
    if found is not None:
        try:
            missing = not stat.S_ISREG(_retry((root / PROGRESS).stat).st_mode)
        except FileNotFoundError:
            missing = True
        found += [PROGRESS] if missing else []
    return found


def findings(root: Path) -> list[str]:
    found = _found(root)
    if found != []:
        found = _found(root)
    return [LIST] if found is None else found


def reason(found: list[str]) -> str | None:
    if not found:
        return None
    if found[0] == LIST:
        return (f"errorlimit's record of its own writes ({LIST}) is missing, for example after `git stash "
                "--all`, so no protected file can be vouched for (rule: protected paths). Stop and tell the "
                "owner; a new session checks everything again.")
    return (f"protected files changed or deleted by something other than errorlimit: {', '.join(found)} (rule: "
            "protected paths; a command got past the command guard; committing does not make a change "
            "acceptable). Do not try to repair it; stop and tell the owner. A change the owner made by hand "
            "is accepted when they start a new session.")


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
    return (f"Claude Code settings would switch errorlimit off: {'; '.join(off)} (rule: verifier-owned state; "
            "errorlimit's checks run as hooks). Do not change it back yourself; stop and tell the owner.")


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
