from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from lib.core import hook_context
from lib.facts import _text
from lib.handoff import _records

START_TOOL = "mcp__ccd_session__start_session"
GOAL_COMMAND = re.compile(r"<command-name>/goal</command-name>.*?<command-args>(.*?)</command-args>", re.S)
GOAL_OFF = ("clear", "stop", "off", "reset", "none", "cancel")
GOAL_WAIT = ("errorlimit: a /goal is active. Its judge re-prompts this session at every turn end unless a subagent or a "
             "background shell command is still running; another session at work does not count, so ending the turn "
             "to wait for one starts a loop of \"still waiting\" replies. Before you end a turn that waits for a "
             "session, start a wait: the Bash tool with run_in_background true and the command `sleep 1500`. The "
             "session's report still reaches you while it runs. If the wait ends while the session is still working, "
             "start another; once you wait for no session, stop it with TaskStop.")


def goal_active(transcript: Any) -> bool:
    active = False
    for rec in _records(transcript)[0]:
        status = rec.get("attachment") if rec.get("type") == "attachment" else None
        if isinstance(status, dict) and status.get("type") == "goal_status":
            active = not (status.get("met") or status.get("failed"))
        elif rec.get("type") == "user":
            command = GOAL_COMMAND.search(_text((rec.get("message") or {}).get("content")))
            if command and command.group(1).strip():
                active = command.group(1).strip().lower() not in GOAL_OFF
    return active


def after_message(payload: dict) -> str | None:
    tool = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    to_session = tool == START_TOOL or str(tool_input.get("to") or tool_input.get("session_id") or "").startswith("local_")
    return GOAL_WAIT if to_session and goal_active(payload.get("transcript_path")) else None


def post_message(root: Path, payload: dict, config: dict | None = None) -> int:
    why = after_message(payload)
    return hook_context(why, "PostToolUse") if why else 0
