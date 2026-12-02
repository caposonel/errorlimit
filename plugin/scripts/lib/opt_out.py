from __future__ import annotations

import json
from pathlib import Path

from lib.comment_check import MARKS, _mark, _pairs
from lib.core import main_folder

SWITCHES = {"design_rules.json": ("skip", "the design check"), "draft_rules.json": ("second_reader", "the second reader")}
SAID = "the owner's choice"


def _guarded(path: Path) -> bool:
    return path.name in SWITCHES and path.parent.name == ".claude"


def _switch(path: Path, text: str | None) -> str:
    try:
        data = json.loads(text.lstrip("\ufeff")) if text is not None else {}
    except ValueError:
        return "invalid"
    key = SWITCHES[path.name][0]
    return json.dumps(data[key]) if isinstance(data, dict) and key in data else "default"


def _off(path: Path, before: str | None, after: str | None) -> bool:
    return after is not None and _switch(path, before) != _switch(path, after)


def reason(path: Path, done: str) -> str:
    key, what = SWITCHES[path.name]
    return (f"errorlimit: {path} {done}: an agent may not change or break `{key}` there, because it turns {what} off "
            f"or narrows it ({SAID}). Other keys may change. If the owner wants it, give the owner a paste-ready "
            "PowerShell command that makes the change, to run in their own terminal, where no hook runs; do not run it "
            "yourself through any tool.")


def edit_reason(tool_name: str, tool_input: dict, raw: str, root: Path) -> str | None:
    path = Path(raw) if Path(raw).is_absolute() else root / raw
    if not _guarded(path):
        return None
    before = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else None
    pairs = _pairs(tool_name, tool_input, path)
    if len(pairs) != 1 or pairs[0][0] != (before or ""):
        return None
    return reason(path, "was not changed") if _off(path, before, pairs[0][1]) else None


def _watched(root: Path) -> list[Path]:
    homes = dict.fromkeys([root, main_folder(root)])
    return [home / ".claude" / name for home in homes for name in SWITCHES]


def before_shell(payload: dict, root: Path) -> None:
    mark = _mark(payload)
    if mark:
        MARKS.mkdir(exist_ok=True)
        files = {str(p): p.read_bytes().decode("latin-1") if p.is_file() else None for p in _watched(root)}
        mark.with_suffix(".rules").write_text(json.dumps(files), encoding="utf-8")


def _text(raw: str | None) -> str | None:
    return None if raw is None else raw.encode("latin-1").decode("utf-8", "replace")


def after_shell(payload: dict) -> str | None:
    mark = _mark(payload)
    saved = mark.with_suffix(".rules") if mark else None
    if not saved or not saved.is_file():
        return None
    files = json.loads(saved.read_text(encoding="utf-8"))
    saved.unlink()
    undone = []
    for name, before in files.items():
        path = Path(name)
        after = path.read_bytes().decode("latin-1") if path.is_file() else None
        if _off(path, _text(before), _text(after)):
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before.encode("latin-1"))
            undone.append(reason(path, "was put back as it was before the command"))
    return " ".join(undone) or None
