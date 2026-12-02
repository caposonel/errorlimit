from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

TEMP_PREFIX = "errorlimit-"
STALE_AFTER_S = 86400
KEEP_RECORDS = 20
_ATTEMPTS = 3


def _clear_read_only(func, path, _exc) -> None:
    os.chmod(path, stat.S_IWRITE)
    func(path)


def remove_tree(path: Path) -> str | None:
    import shutil
    path = Path(path)
    hook = {"onexc": _clear_read_only} if sys.version_info >= (3, 12) else {"onerror": _clear_read_only}
    last = ""
    for attempt in range(_ATTEMPTS):
        if not path.exists():
            return None
        try:
            shutil.rmtree(path, **hook)
        except OSError as exc:
            last = f"{type(exc).__name__}: {exc}"
        if not path.exists():
            return None
        time.sleep(0.2 * (attempt + 1))
    return f"could not remove {path}" + (f" ({last})" if last else "")


def sweep_stale_temp(base: Path | None = None, max_age_s: float = STALE_AFTER_S) -> list[str]:
    base = Path(base) if base else Path(tempfile.gettempdir())
    now = time.time()
    problems = []
    try:
        entries = list(base.iterdir())
    except OSError as exc:
        return [f"could not list {base}: {exc}"]
    for entry in entries:
        try:
            stale = (entry.name.startswith(TEMP_PREFIX) and entry.is_dir() and not entry.is_symlink()
                     and now - entry.stat().st_mtime > max_age_s)
        except OSError:
            continue
        if stale:
            problem = remove_tree(entry)
            if problem:
                problems.append(problem)
    return problems


def keep_newest(folder: Path, n: int, match: Callable[[Path], bool]) -> list[str]:
    folder = Path(folder)
    if not folder.is_dir():
        return []
    chosen = []
    for p in folder.iterdir():
        try:
            if match(p):
                chosen.append((p.stat().st_mtime, p))
        except OSError:
            continue
    chosen.sort(key=lambda t: t[0], reverse=True)
    problems = []
    for _, old in chosen[n:]:
        if old.is_dir() and not old.is_symlink():
            problem = remove_tree(old)
        else:
            try:
                old.unlink()
                problem = None
            except FileNotFoundError:
                problem = None
            except OSError as exc:
                problem = f"could not remove {old} ({exc})"
        if problem:
            problems.append(problem)
    return problems


def prune_records(root: Path) -> list[str]:
    state_dir = Path(root) / ".errorlimit"
    return (keep_newest(state_dir / "verify", KEEP_RECORDS, lambda p: p.suffix == ".json")
            + keep_newest(state_dir / "review", KEEP_RECORDS, lambda p: p.is_dir() and (p / "findings.json").is_file()))
