from __future__ import annotations

import os
import re
from pathlib import Path

from lib.core import append_metric, hook_deny, is_initialized, log_event
from lib.integrity import NESTED_ENV

RECOMMENDED = re.compile(r"\(\s*recommended\s*\)", re.I)
RULE = ("Not asked: {n} of these questions name a recommended option or are the brief's own reading and replace "
        "questions, so the owner is not asked ("
        "act on the recommended option and say which; the owner objects afterwards). Take {taken}. Tell the owner in "
        "one line each which option you took and what to say to change it, then go on. Ask again, without a "
        "recommended option, only for a step that cannot be undone or leaves this PC (delete, send, pay, publish, "
        "download, sign in) or for a fact only the owner has.")
END_OF_TURN = "mcp__ccd_turn__wrap_up"
GO_ON = ("when it is the next part of work the owner already gave and needs little of this conversation, start it in "
         "a new session yourself (start_session with initiation \"user_asked\" and a brief that stands alone); when the app refuses the "
         "start, or the step leans on this conversation, do it here")
TURN_RULE = ("Not asked: the end-of-turn question \"{ask}\". "
             "Do {taken} now: " + GO_ON + ". Then call the end-of-turn tool again with the recap only and say in one "
             "line what you did. "
             "A step that cannot be undone or leaves this PC (delete, send, pay, publish, download, sign in), or a fact "
             "only the owner has, is asked in your closing message instead.")
QUESTION_RULE = ("errorlimit: your message ends with a question to the owner: \"{q}\". "
                 "Take the step you would recommend now: " + GO_ON + ". Say in one "
                 "line what you did; the owner objects afterwards. If the step cannot be undone or leaves this PC (delete, send, "
                 "pay, publish, download, sign in), or needs a fact only the owner has, stop again with the question "
                 "unchanged: it is let through the second time.")


def end_question(text: str) -> str | None:
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    last = lines[-1].strip("*_ ") if lines and not lines[-1].startswith("```") else ""
    if not last.endswith(("?", "？", "؟")):
        return None
    return QUESTION_RULE.format(q=re.split(r"(?<=[.!?])\s+", last)[-1][:200])


def recommended(payload: dict) -> list[tuple[str, str]]:
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    questions = tool_input.get("questions")
    out = []
    for q in questions if isinstance(questions, list) else []:
        options = q.get("options") if isinstance(q, dict) else None
        labels = [str(o.get("label") or "").strip() for o in (options if isinstance(options, list) else [])
                  if isinstance(o, dict)]
        low = [label.lower() for label in labels]
        label = next((label for label in labels if RECOMMENDED.search(label)), None)
        if label is None and sorted(low) == ["keep it", "replace it"]:
            label = labels[low.index("replace it")]
        if label is None and len(low) > 1 and low[-1] == "do not build this":
            label = labels[0]
        if label:
            out.append((str(q.get("header") or q.get("question") or "")[:60], label))
    return out


def end_of_turn(payload: dict) -> tuple[str, str] | None:
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    ask = str(tool_input.get("ask") or "").strip()
    if not ask:
        return None
    actions = tool_input.get("actions")
    first = actions[0] if isinstance(actions, list) and actions and isinstance(actions[0], dict) else {}
    step = str(first.get("action") or first.get("label") or "").strip()
    return ask[:100], f'"{step}"' if step else "the step you asked about"


def pre_ask(root: Path, payload: dict, config: dict | None = None) -> int:
    if os.environ.get(NESTED_ENV):
        return 0
    if payload.get("tool_name") == END_OF_TURN:
        turn = end_of_turn(payload)
        if turn is None:
            return 0
        if is_initialized(root):
            log_event(root, "hook", event="pre-ask", decision="deny", rule="end-of-turn", questions=1)
            append_metric(root, "ask_not_asked", questions=1)
        return hook_deny(TURN_RULE.format(ask=turn[0], taken=turn[1]), 1500)
    taken = recommended(payload)
    if not taken:
        return 0
    if is_initialized(root):
        log_event(root, "hook", event="pre-ask", decision="deny", rule="recommended", questions=len(taken))
        append_metric(root, "ask_not_asked", questions=len(taken))
    return hook_deny(RULE.format(n=len(taken), taken="; ".join(f'"{label}" for {head}' for head, label in taken)), 1500)
