from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from lib.core import clip_reason, emit_json, git
from lib.facts import session_events
from lib.hooks_prompt import first_time

WRITES = ("Write", "Edit", "MultiEdit")
MARKS = ("MERGE_HEAD", "rebase-merge", "rebase-apply")
HOW = ("errorlimit: commit the files this session changed, now and without asking the owner, unless the owner said in "
       "this session not to commit. In each folder below run `git --literal-pathspecs add` on each file by name (never "
       "`-A` or `-u`), then `git --literal-pathspecs commit -m \"<what changed>\" -- <the same files>`, so nothing "
       "another session staged goes in; leave out any file that holds a secret. Push only if the owner asked for it in "
       "this session. Sent once per change. The files not committed: ")


def same(name: str) -> str:
    return name.lower() if os.name == "nt" else name


def edited(root: Path, payload: dict) -> dict[Path, str]:
    transcript = Path(str(payload.get("transcript_path") or ""))
    if not payload.get("transcript_path") or not transcript.is_file():
        return {}
    files: dict[Path, str] = {}
    for event in session_events(transcript):
        what = str((event.get("input") or {}).get("file_path") or "")
        if event.get("name") in WRITES and what and not event.get("error"):
            path = Path(what)
            files[(path if path.is_absolute() else root / path).resolve()] = str(event.get("ts") or "")
    return dict(list(files.items())[-60:])


def dirty(top: Path, paths: list[Path]) -> list[str]:
    out = git(top, "--literal-pathspecs", "status", "--porcelain", "-z", "-uall", "--", *map(str, paths)).stdout
    names, fields, i = [], out.split("\0"), 0
    while i < len(fields):
        if len(fields[i]) > 3:
            names.append(fields[i][3:])
            i += fields[i][0] in "RC"
        i += 1
    return names


def committed_since(top: Path, name: str, when: str) -> bool:
    try:
        edit = datetime.fromisoformat(when.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return False
    last = git(top, "--literal-pathspecs", "log", "-1", "--format=%ct", "--", name).stdout.strip()
    return last.isdigit() and int(last) > edit


def busy(top: Path) -> bool:
    proc = git(top, "rev-parse", *[part for mark in MARKS for part in ("--git-path", mark)])
    marks = [top / line for line in proc.stdout.splitlines() if line.strip()]
    return (proc.returncode != 0 or any(mark.exists() for mark in marks)
            or git(top, "symbolic-ref", "-q", "HEAD").returncode != 0)


def uncommitted(root: Path, payload: dict) -> dict[str, list[str]]:
    tops: dict[Path, str] = {}
    by_top: dict[str, dict[str, str]] = {}
    for path, when in edited(root, payload).items():
        folder = path.parent
        if not folder.is_dir():
            continue
        if folder not in tops:
            proc = git(folder, "rev-parse", "--show-toplevel")
            tops[folder] = proc.stdout.strip() if proc.returncode == 0 else ""
        top = tops[folder]
        if top and path.is_relative_to(Path(top).resolve()):
            by_top.setdefault(top, {})[same(path.relative_to(Path(top).resolve()).as_posix())] = when
    found: dict[str, list[str]] = {}
    for top, files in sorted(by_top.items()):
        here = Path(top)
        names = [name for name in dirty(here, [here / rel for rel in files])
                 if same(name) in files and not committed_since(here, name, files[same(name)])]
        if names and not busy(here):
            found[top] = sorted(names)
    return found


def stamp(path: Path) -> str:
    try:
        info = path.stat()
    except OSError:
        return "gone"
    return f"{info.st_mtime_ns} {info.st_size}"


def at_stop(root: Path, payload: dict) -> str | None:
    if payload.get("permission_mode") == "plan":
        return None
    listed, left = [], 1300
    for top, names in uncommitted(root, payload).items():
        items = {f"commit {top}/{name} {stamp(Path(top) / name)}": name for name in names}
        fresh = [items[item] for item in first_time(payload, list(items))]
        shown = []
        for name in fresh:
            if left < len(name):
                break
            shown.append(name)
            left -= len(name) + 2
        more = len(fresh) - len(shown)
        if fresh:
            listed.append(f"in {top}: {', '.join(shown)}"
                          + (f" and {more} more that `git status` there lists" if more else ""))
    return HOW + "; ".join(listed) + "." if listed else None


def send(reason: str | None, note: str) -> int:
    if not reason:
        return emit_json({"systemMessage": note}) if note else 0
    return emit_json({"decision": "block", "reason": clip_reason(reason, 2000), **({"systemMessage": note} if note else {})})
