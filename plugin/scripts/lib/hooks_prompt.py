from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
from pathlib import Path

from lib.core import hook_context, log_event
from lib.facts import TAIL, _text

REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
NOT_OWNER = re.compile(r"\s*(?:<task-notification\b|<side-sessions-event\b|<ci-monitor-event\b|\[SYSTEM NOTIFICATION"
                       r"|<cross-session-message\b|<agent-message\b|Another Claude session sent a message:)")
QUOTED = Path(tempfile.gettempdir()) / "errorlimit-quoted"
BRIEF = re.compile(r"\A(?:\s*<system-reminder>.*?</system-reminder>)*\s*(?:Background|Task) \(from the session that "
                   r"started", re.S)
CARDS = Path(tempfile.gettempdir()) / "errorlimit-cards"
CHOSE = 'The user chose "New session"'
SUMMARY = "This session is being continued from a previous conversation"
RE_PROMPT = "Stop hook feedback:"
SIDE_EVENT = "<side-sessions-event"
PROPOSED = re.compile(r'Proposed ".*?" \(task_id: (task_[0-9A-Za-z]+)\)', re.S)
OFFER_S = 86400
CARD_S = 7 * 86400


def owner_words(prompt: str) -> str:
    text = REMINDER.sub("", prompt).strip()
    return "" if NOT_OWNER.match(text) else text


def scheduled(raw: str) -> bool:
    return REMINDER.sub("", raw).lstrip().startswith("<scheduled-task")


def is_own(payload: dict) -> bool:
    raw = str(payload.get("prompt") or "")
    return not (BRIEF.match(raw) or scheduled(raw))


def own_switches(payload: dict, prompt: str) -> list[str]:
    from lib import opt_out
    return opt_out.owner_said(prompt, payload.get("session_id")) if is_own(payload) else []


def _records(transcript: object) -> list[dict]:
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - TAIL))
            lines = fh.read().decode("utf-8-sig", "replace").splitlines()
    except (OSError, TypeError):
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and not rec.get("isSidechain"):
            out.append(rec)
    return out


def _chosen_here(transcript: object, task_id: str) -> bool:
    for rec in _records(transcript):
        content = (rec.get("message") or {}).get("content") if rec.get("type") == "user" else None
        for block in content if isinstance(content, list) else ():
            if isinstance(block, dict) and block.get("type") == "tool_result":
                text = _text(block.get("content"))
                if text.startswith(CHOSE) and f"(task_id: {task_id})" in text:
                    return True
    return False


def _owner_turn(transcript: object) -> bool:
    for rec in reversed(_records(transcript)):
        content = (rec.get("message") or {}).get("content")
        if rec.get("type") != "user" or rec.get("isMeta") or (isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") == "tool_result" for block in content)):
            continue
        origin, text = rec.get("turnOrigin"), _text(content)
        if REMINDER.sub("", text).lstrip().startswith(SIDE_EVENT):
            continue
        if origin == "human":
            return True
        if origin not in (None, "sdk") or rec.get("isCompactSummary") or text.lstrip().startswith((SUMMARY, RE_PROMPT)):
            return False
        return bool(owner_words(text)) and is_own({"prompt": text})
    return False


def _path(task_id: str) -> Path:
    return CARDS / hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:16]


def _keep(task_id: str, given: dict, seconds: int) -> None:
    CARDS.mkdir(parents=True, exist_ok=True)
    brief = {"prompt": str(given["prompt"]), "background": str(given.get("background") or ""),
             "until": time.time() + seconds}
    _path(task_id).write_text(json.dumps(brief), encoding="utf-8")


def before_start(_root: Path, payload: dict, _config: object = None) -> int:
    given = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    task_id, transcript = str(given.get("proposal_id") or ""), payload.get("transcript_path")
    if given.get("initiation") == "user_asked" and given.get("prompt") and _owner_turn(transcript):
        _keep(str(given["prompt"]), given, OFFER_S)
    elif task_id and not given.get("prompt") and not _owner_turn(transcript):
        _path(task_id).unlink(missing_ok=True)
    elif task_id and given.get("prompt") and _chosen_here(transcript, task_id):
        _keep(task_id, given, OFFER_S)
    return 0


def after_start(_root: Path, payload: dict, _config: object = None) -> int:
    given = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    said = json.dumps(payload.get("tool_response"), ensure_ascii=False).replace('\\"', '"')
    found = PROPOSED.search(said)
    if given.get("initiation") == "own_initiative" and given.get("prompt") and found:
        _keep(found.group(1), given, CARD_S)
    return 0


def chosen(first: str) -> bool:
    if not BRIEF.match(first) or not CARDS.is_dir():
        return False
    for path in CARDS.iterdir():
        try:
            brief = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            continue
        if time.time() > brief["until"]:
            path.unlink(missing_ok=True)
        elif brief["prompt"] in first and brief["background"] in first:
            path.unlink(missing_ok=True)
            return True
    return False


def user_prompt(root: Path, payload: dict, config: dict) -> int:
    prompt = owner_words(str(payload.get("prompt") or ""))
    if not prompt:
        return 0
    from lib import integrity, stop_holds
    own = is_own(payload) or chosen(str(payload.get("prompt") or ""))
    outside = integrity.accept_at_owner(root, payload.get("session_id")) if own else None
    lines = [f"Protected files changed outside errorlimit since the last session, accepted now at the owner's "
             f"first message: {', '.join(outside)}. Tell the owner, in case they did not change them."] if outside else []
    lines += stop_holds.take(payload) + own_switches(payload, prompt)
    log_event(root, "hook", event="user-prompt", words=len(prompt.split()))
    return hook_context("\n".join(lines), "UserPromptSubmit") if lines else 0
