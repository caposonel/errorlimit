from __future__ import annotations

import os
from pathlib import Path

from lib import bash_watch, opt_out
from lib.core import emit_json, hook_context, hook_deny
from lib.hooks_guard import package_gate, send_back, tool_path
from lib.integrity import NESTED_ENV

EVENTS = ("pre-edit", "pre-bash", "post-bash", "stop", "user-prompt", "pre-ask", "pre-start", "post-start")
WHAT = {"stop": "second reader", "pre-bash": "check before a shell command",
        "pre-ask": "question check", "pre-start": "record of the owner's choice on an offer card",
        "post-start": "record of a card proposed to the owner",
        "user-prompt": "note from the last turn"}


def run(event: str, payload: dict, root: Path) -> int:
    if os.environ.get(NESTED_ENV) or event not in EVENTS:
        return 0
    try:
        if event == "pre-ask":
            from lib import ask
            return ask.pre_ask(root, payload)
        if event in ("pre-start", "post-start"):
            from lib import hooks_prompt
            return (hooks_prompt.before_start if event == "pre-start" else hooks_prompt.after_start)(root, payload)
        if event == "pre-bash":
            tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
            gate = package_gate(str(tool_input.get("command") or ""))
            if gate:
                return hook_deny(gate[2])
            bash_watch.before_shell(payload)
            opt_out.before_shell(payload, root)
            return 0
        if event == "user-prompt":
            from lib.hooks_prompt import own_switches, owner_words
            prompt = owner_words(str(payload.get("prompt") or ""))
            from lib import stop_holds
            lines = (stop_holds.take(payload) + own_switches(payload, prompt)) if prompt else []
            return hook_context("\n".join(lines), "UserPromptSubmit") if lines else 0
        if event == "post-bash":
            bash_watch.shell_started(payload)
            return send_back([opt_out.after_shell(payload)])
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        raw = tool_path(tool_input)
        if event == "stop":
            from lib.hooks_session import stop
            return stop(root, payload, None)
        why = opt_out.edit_reason(str(payload.get("tool_name") or ""), tool_input, raw, root,
                                  payload.get("session_id")) if raw else None
        return hook_deny(why) if why else 0
    except Exception as exc:
        what = WHAT.get(event, "no-comments check")
        message = f"errorlimit: the {what} failed ({type(exc).__name__}: {exc}); nothing was stopped."
        return emit_json({"systemMessage": message[:400]})
