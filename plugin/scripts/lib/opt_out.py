from __future__ import annotations

import json
import re
from pathlib import Path

from lib.bash_watch import MARKS, _mark
from lib.core import main_folder

SWITCHES = {"draft_rules.json": ("second_reader", "the second reader")}


def _notebook_code(text: str) -> str:
    try:
        cells = json.loads(text).get("cells") or [] if text.strip() else []
    except (json.JSONDecodeError, AttributeError):
        return ""
    sources = [c.get("source") or "" for c in cells if isinstance(c, dict) and c.get("cell_type") == "code"]
    return "\n".join(s if isinstance(s, str) else "".join(s) for s in sources)


def _pairs(tool_name: str, tool_input: dict, path: Path) -> list[tuple[str, str]]:
    before = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    if tool_name == "NotebookEdit":
        if tool_input.get("cell_type") == "markdown" or tool_input.get("edit_mode") == "delete":
            return []
        return [(_notebook_code(before), str(tool_input.get("new_source") or ""))]
    if tool_name == "Write":
        return [(before, str(tool_input.get("content") or ""))]
    raw = tool_input.get("edits") or [] if tool_name == "MultiEdit" else [tool_input] if tool_name == "Edit" else []
    edits = [(str(e.get("old_string") or ""), str(e.get("new_string") or ""), bool(e.get("replace_all")))
             for e in raw if isinstance(e, dict)]
    after = before
    for old, new, every in edits:
        if not old or old not in after:
            return [(old, new) for old, new, _ in edits]
        after = after.replace(old, new) if every else after.replace(old, new, 1)
    return [(before, after)] if edits else []


def _named(session_id: object) -> Path | None:
    key = re.sub(r"[^\w-]", "", str(session_id or ""))
    return MARKS / f"{key}.named" if key else None


def owner_said(prompt: str, session_id: object) -> list[str]:
    mark = _named(session_id)
    if not mark:
        return []
    said = " ".join(prompt.lower().replace("_", " ").split())
    names = [name for name, (_, what) in SWITCHES.items() if what[4:] in said or name[:-5].replace("_", " ") in said]
    if not names:
        mark.unlink(missing_ok=True)
        return []
    MARKS.mkdir(exist_ok=True)
    mark.write_text(json.dumps(names), encoding="utf-8")
    return [f"errorlimit: the owner's message names {SWITCHES[name][1]}: until their next message this session may "
            f"change `{SWITCHES[name][0]}` in .claude/{name} where the message calls for it; say in your reply what "
            "it changed." for name in names]


def _allowed(path: Path, session_id: object) -> bool:
    mark = _named(session_id)
    return bool(mark and mark.is_file() and path.name in json.loads(mark.read_text(encoding="utf-8")))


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
    return (f"errorlimit: {path} {done}: `{key}` there turns {what} off or narrows it, and the owner's last message "
            f"in this session does not name {what}. Other keys may change. Leave `{key}` as it "
            f"is and go on; where the task cannot be done with {what} on, say so in your reply.")


def edit_reason(tool_name: str, tool_input: dict, raw: str, root: Path, session_id: object = None) -> str | None:
    path = Path(raw) if Path(raw).is_absolute() else root / raw
    if not _guarded(path) or _allowed(path, session_id):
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
        if _off(path, _text(before), _text(after)) and not _allowed(path, payload.get("session_id")):
            if before is None:
                path.unlink()
            else:
                path.write_bytes(before.encode("latin-1"))
            undone.append(reason(path, "was put back as it was before the command"))
    return " ".join(undone) or None
