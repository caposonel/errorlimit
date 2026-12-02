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


def pre_ask(root: Path, payload: dict, config: dict | None = None) -> int:
    taken = recommended(payload)
    if not taken or os.environ.get(NESTED_ENV):
        return 0
    if is_initialized(root):
        log_event(root, "hook", event="pre-ask", decision="deny", rule="recommended", questions=len(taken))
        append_metric(root, "ask_not_asked", questions=len(taken))
    return hook_deny(RULE.format(n=len(taken), taken="; ".join(f'"{label}" for {head}' for head, label in taken)), 1500)
