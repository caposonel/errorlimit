from __future__ import annotations

import json
import os
import time
from pathlib import Path

from lib import ask, bash_watch, core, deslop, facts, integrity, stop_holds
from lib.core import (emit_json, git, hook_block, hook_context, is_initialized, load_state, log_event, read_text,
                      save_state, sha256_file)
from lib.bash_rules import is_artifact
from lib.bash_self import SCRIPT
from lib.hooks_guard import tracked_files_count
from lib.promote import RETIRED


def session_start(root: Path, payload: dict, config: dict) -> int:
    source = str(payload.get("source") or "startup")
    nested = bool(os.environ.get(integrity.NESTED_ENV))
    if source in ("startup", "resume", "fork", "clear") and not nested:
        integrity.defer(root, payload.get("session_id"))
    if not nested:
        state = load_state(root)
        if source in ("startup", "clear"):
            state["session_written_files"] = []
        state["counters"]["tracked_files_at_start"] = tracked_files_count(root)
        save_state(root, state)
    status = git(root, "status", "--short")
    status_lines = [l.strip() for l in status.stdout.splitlines()[:10]] if status.returncode == 0 else []
    lines = [
        f"errorlimit session card ({source}).",
        "git status --short (first 10 lines): " + ("; ".join(status_lines) if status_lines else
                                                   ("clean" if status.returncode == 0 else "unavailable")),
        f"errorlimit's script: python3 \"{SCRIPT.as_posix()}\" <command>. Run errorlimit by this full path, "
        "not through a shell variable or another copy on disk.",
    ]
    log_event(root, "hook", event="session-start", source=source)
    return hook_context("\n".join(lines), "SessionStart")


def promoted_test_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in load_state(root).get("promoted_tests") or []:
        if isinstance(item, dict) and item.get("path"):
            out[str(item["path"])] = str(item.get("sha256") or "")
        elif isinstance(item, str):
            out[item] = ""
    for line in read_text(root / core.STATE_DIR / "promotions.jsonl").splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("path"):
            out[str(rec["path"])] = str(rec.get("sha256") or "")
    return out


def existing_test(root: Path, rel: str) -> bool:
    if any(p == rel or p.startswith(rel + "/") for p, sha in promoted_test_hashes(root).items() if sha != RETIRED):
        return True
    head = git(root, "--literal-pathspecs", "ls-tree", "HEAD", "--", rel)
    return bool(head.stdout.strip()) if head.returncode == 0 else os.path.lexists(root / rel)


def unexplained_tests(root: Path) -> list[str]:
    if git(root, "rev-parse", "--verify", "HEAD").returncode != 0:
        return []
    changed = git(root, "diff", "--name-only", "--no-renames", "-z", "HEAD", "--", "tests").stdout.split("\0")
    changed += git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", "tests").stdout.split("\0")
    promoted = promoted_test_hashes(root)
    head = git(root, "ls-tree", "-r", "-z", "--name-only", "--full-name", "HEAD", "--", "tests")
    existing = set(head.stdout.split("\0")) | {p for p, sha in promoted.items() if sha != RETIRED}
    return [rel for rel in dict.fromkeys(changed) if rel and not is_artifact(rel)
            and (rel in existing or head.returncode != 0)
            and not (rel in promoted and (not promoted[rel] or promoted[rel] == (sha256_file(root / rel) or RETIRED)))]


def check_protected(root: Path, state: dict, before: dict | None = None,
                    session_id: object = None) -> tuple[str | None, str | None]:
    act, tests = bash_watch.outside_tests(root, session_id)
    act, say = (act, None) if act else integrity.settled(root, before, session_id)
    off = integrity.hooks_off(root)
    if off == state["counters"].get("hooks_off"):
        off = None
    else:
        state["counters"]["hooks_off"] = off
        core.save_state(root, state)
    return act, " ".join(s for s in (tests, say, off) if s) or None


def last_assistant_text(payload: dict) -> str:
    text = payload.get("last_assistant_message")
    if isinstance(text, str) and text.strip():
        return text
    path = payload.get("transcript_path")
    if not path:
        return ""
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - 2_000_000))
            data = fh.read().decode("utf-8-sig", "replace")
    except OSError:
        return ""
    for line in reversed(data.splitlines()):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("type") != "assistant":
            continue
        message = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text"]
            if texts:
                return "\n".join(texts)
    return ""


def stop(root: Path, payload: dict, config: dict | None) -> int:
    known = is_initialized(root)

    def log(**fields: object) -> None:
        if known:
            log_event(root, "hook", event="stop", **fields)

    if os.environ.get(integrity.NESTED_ENV):
        log(decision="allow", rule="nested")
        return 0
    if payload.get("stop_hook_active"):
        log(decision="allow", rule="stop_hook_active")
        return 0
    reason, protected = (check_protected(root, load_state(root), session_id=payload.get("session_id")) if known
                         else (None, None))
    rule = "integrity" if reason else ""
    reported: list[tuple[str, str]] = []
    if reason is None:
        rule, reason, reported = stop_holds.sift(config, payload, (
            lambda: ("deslop", deslop.guarded(root, deslop.at_stop, payload)),
            lambda: ("draft", facts.guarded(root, "stop", facts.at_stop, root, payload, last_assistant_text(payload)))))
    asked = ask.end_question(last_assistant_text(payload))
    if asked:
        reason, rule = " ".join(r for r in (reason, asked) if r), rule or "question"
    if reason:
        reason = f"{reason} {protected}" if protected else reason
        log(decision="block", rule=rule, reason=reason[:300])
        return hook_block(reason)
    log(decision="allow", rule="")
    reported = [("protected", protected), *reported] if protected else reported
    for name, text in reported:
        log(decision="report", rule=name, reason=text[:300])
    note = stop_holds.keep(payload, reported)
    return emit_json({"systemMessage": note}) if note else 0


def session_end(root: Path, payload: dict, config: dict) -> int:
    if os.environ.get(integrity.NESTED_ENV):
        return 0
    t0 = time.monotonic()
    session_id = str(payload.get("session_id") or "unknown")
    integrity.forget(root, session_id)
    state = load_state(root)
    state["session_written_files"] = []
    save_state(root, state)
    log_event(root, "hook", event="session-end", session_id=session_id,
              elapsed_ms=int((time.monotonic() - t0) * 1000))
    return 0
