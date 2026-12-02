from __future__ import annotations

import os
from pathlib import Path

from lib import comment_check, curate, deslop, design, drafts, goal_wait, handoff, opt_out, web_pages
from lib.core import emit_json, hook_block, hook_context, hook_deny, rel_path
from lib.hooks_guard import send_back, tool_path
from lib.integrity import NESTED_ENV

EVENTS = ("pre-edit", "session-start", "pre-bash", "post-bash", "post-edit", "stop", "user-prompt", "pre-clear",
          "session-end", "pre-message", "post-message", "pre-ask")
WHAT = {"session-start": "curation scan or handoff", "post-edit": "design check", "stop": "second reader or handoff",
        "session-end": "handoff", "pre-message": "check before a message to a sub-session",
        "post-message": "goal wait note",
        "pre-ask": "question check",
        "user-prompt": "rule match or source search"}


def run(event: str, payload: dict, root: Path) -> int:
    if os.environ.get(NESTED_ENV) or event not in EVENTS:
        return 0
    try:
        if event == "pre-clear":
            return handoff.pre_clear(root, payload)
        if event == "pre-message":
            return handoff.pre_message(root, payload)
        if event == "pre-ask":
            from lib import ask
            return ask.pre_ask(root, payload)
        if event == "post-message":
            return goal_wait.post_message(root, payload)
        if event == "session-end":
            handoff.at_end(payload)
            return 0
        if event == "pre-bash":
            comment_check.before_shell(payload)
            opt_out.before_shell(payload, root)
            return 0
        if event == "user-prompt":
            from lib import sources
            from lib.hooks_prompt import owner_words, rules_note
            prompt = owner_words(str(payload.get("prompt") or ""))
            from lib import stop_holds
            lines = (sources.note(root, prompt) + rules_note(root, prompt, payload) + stop_holds.take(payload)) if prompt else []
            return hook_context("\n".join(lines), "UserPromptSubmit") if lines else 0
        if event == "post-bash":
            started = comment_check.shell_started(payload)
            looked, seen = design.guarded(root, "post-bash", design.after_shell, root, started) if started else (None, None)
            found = comment_check.shell_added(payload, root)
            return send_back([comment_check.shell_reason(found) if found else "", looked, opt_out.after_shell(payload)], seen)
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        raw = tool_path(tool_input)
        if event == "post-edit":
            if not raw:
                return 0
            looked, seen = design.guarded(root, "post-edit", design.after_write, root,
                                          [Path(raw) if Path(raw).is_absolute() else root / raw])
            return send_back([looked], seen)
        if event == "stop":
            from lib.hooks_session import last_assistant_text
            active = payload.get("stop_hook_active")
            pages, web = web_pages.guarded(root, payload, last_assistant_text(payload))
            from lib import stop_holds
            first = () if active else (
                lambda: ("deslop", deslop.guarded(root, deslop.at_stop, payload)),
                lambda: ("pages" if pages else "draft", " ".join(r for r in (pages, drafts.guarded(
                    root, "stop", drafts.at_stop, root, payload, last_assistant_text(payload))) if r) or None))
            _, reason, reported = stop_holds.sift(None, payload, (*first, lambda: ("handoff", handoff.at_stop(payload))))
            if reason:
                return hook_block(reason)
            if active:
                return web_pages.shown(web, stop_holds.keep(payload, reported))
            from lib import commits, readers
            note = drafts.guarded(root, "stop readers", readers.under_answer, root, payload, last_assistant_text(payload))
            commit = deslop.guarded(root, commits.at_stop, payload)
            if commit and not stop_holds.holds(None, "commit"):
                reported, commit = [*reported, ("commit", commit)], None
            return commits.send(commit, " ".join(m for m in (web, note, stop_holds.keep(payload, reported)) if m))
        if event == "pre-edit":
            why = opt_out.edit_reason(str(payload.get("tool_name") or ""), tool_input, raw, root) if raw else None
            if why:
                return hook_deny(why)
            rel = rel_path(root, raw) if raw else ""
            if rel:
                found = comment_check.added_comments(str(payload.get("tool_name") or ""), tool_input, root / rel, root)
                if found:
                    return hook_deny(comment_check.deny_reason(rel, found))
            return 0
        from lib.hooks_prompt import forget_quoted
        forget_quoted(payload)
        return handoff.start_context(payload, curate.start_line(curate.claude_home(), root))
    except Exception as exc:
        what = WHAT.get(event, "no-comments check")
        message = f"errorlimit: the {what} failed ({type(exc).__name__}: {exc}); nothing was stopped."
        return emit_json({"systemMessage": message[:400]})
