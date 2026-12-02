from __future__ import annotations

import datetime as _dt
import glob
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from lib.core import STATE_DIR, hook_context, hook_deny, log_event, read_text
from lib.curate import claude_home
from lib.facts import TAIL, _norm, _text, session_events
from lib.integrity import NESTED_ENV

HEADINGS = ("Goal", "Done", "State", "Decisions", "Failed", "Next", "Unknown")
NEEDS_WORDS = ("Goal", "Done", "State", "Next")
EXISTING = ("Done", "State")
MAX_CHARS = 6000
AT_TOKENS = 150_000
CLEAR_TOOL = "mcp__ccd_session_mgmt__clear_session"
RUN_TOOL = "mcp__scheduled-tasks__run_scheduled_task"
SEND_TOOL = "mcp__ccd_session_mgmt__send_message"
LOADER = "errorlimit-load-handoffs"
LOAD_WITHIN_S = 900
SETTLE_S = 3
LOAD = ("errorlimit: your context was cleared and your handoff has been put back at the start of this context. Its Goal "
        "is your goal for this session. After the one line for the owner, go on with the handoff's Next and keep "
        "working until what the Goal calls done is true; do not stop to ask what comes next while Next still has a "
        "step you can do. Start nothing, and say in a line what you wait for, if Next waits on an answer from the "
        "owner or from another session, if the owner has written since the clear, or if the handoff is marked as not "
        "current.")
LOAD_OPENS = LOAD[:LOAD.index(". ")]
ALONE_ROUNDS = 5
WAITS = (f"this session has cleared and gone on by itself {ALONE_ROUNDS} times in a row with no message from the owner "
         "or another session, so after this clear it waits for a message: say so in your report, ")
AGAIN = "errorlimit: a session cleared after you started. Run your steps again from step 1."
RELOAD = (f"once the clear's result says it was accepted (not in the same message), call the tool `{RUN_TOOL}` with "
          f"taskId `{LOADER}`: its helper restarts this session from the handoff. If it answers that the task is "
          f"already running in a session, call `{SEND_TOOL}` with that session_id and the message `{AGAIN}`")
BUSY = re.compile(r"already running in session (local_[\w-]+)")
FROM_SESSION = ("sdk", "host_synthetic", "peer")
KEPT_ASKS = 3
ASK_CHARS = 900
ANSWER_CHARS = 2200
EMPTY = re.compile(r"^[\s\-*.]*(none|n/?a|nothing|todo|tbd)?[\s\-*.]*$", re.I)
POINTS_BACK = re.compile(r"\b(as discussed|as mentioned|as (?:we|i) said|see above|mentioned above|described above|"
                         r"(?:earlier|above) in (?:this|the) conversation|the conversation above)\b", re.I)
ABSOLUTE = re.compile(r"`((?:[A-Za-z]:[\\/]|~[\\/]|/)[^`\n*<>]+?)(?::\d+)?`")
NOT_PATH = re.compile(r"/@|//\s")
BRACES = re.compile(r"\{([^{}]*,[^{}]*)\}")
RANGE = re.compile(r"(?<=[^\\/.])\.\.[^\\/.]*")
PLACEHOLDER = re.compile(r"(?<=[a-z-])N(?=$|[\\/.])")
QUOTED = re.compile(r'"([^"]{20,})"|“([^”]{20,})”')
BRIEF = re.compile(r"\A(?:\s*<system-reminder>.*?</system-reminder>)*\s*(?:Background|Task) \(from the session that "
                   r"started", re.S)
HOW = ("Write it with these seven headings, each starting with `## `: Goal (the request you were given, quoted word "
       "for word in double quotes, and what done means), Done (what is finished, each with its evidence: command and "
       "result, commit, file), State (files changed, branch and commit, what is uncommitted, what is still running or "
       "left open), Decisions (each with its reason, and corrections you were given word for word), Failed (what was "
       "tried and did not work), Next (the first concrete step and the files to read for it, or whose answer it "
       "waits for: after the clear the session goes on with Next by itself), Unknown (unverified "
       "claims, and any question you asked and are waiting on, with what each answer would mean). At most "
       f"{MAX_CHARS} characters: point at files, do not copy them. In Done and State put every path in backticks, "
       "absolute; a deleted or planned file goes without backticks. Write for a reader who has nothing but this file.")


def flat(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def key() -> str:
    if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED") == "0":
        return ""
    return flat(os.environ.get("CLAUDE_CODE_HOST_SESSION_ID") or "")


def path_for(name: str) -> Path:
    return Path.home() / STATE_DIR / "handoffs" / f"{name}.md"


def sections(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        head = re.match(r"^##\s+(.+?)\s*$", line)
        if head:
            current = head.group(1).strip().rstrip(":")
            out[current] = ""
        elif current is not None:
            out[current] += line + "\n"
    return out


def problems(text: str, seen: str | None = None) -> list[str]:
    found = sections(text)
    out = [f"the heading `## {h}` is missing" for h in HEADINGS if h not in found]
    out += [f"`## {h}` is empty" for h in HEADINGS if h in found and not found[h].strip()]
    out += [f"`## {h}` says nothing: write it in a sentence" for h in NEEDS_WORDS
            if found.get(h, "").strip() and EMPTY.match(found[h])]
    quotes = [a or b for a, b in QUOTED.findall(found.get("Goal", ""))]
    if "Goal" in found and not quotes:
        out.append("`## Goal` quotes nothing: copy the request word for word, in double quotes")
    elif quotes and seen is not None and not any(_norm(q) in seen for q in quotes):
        out.append("no quoted passage in `## Goal` is in the messages this session received, word for word: copy the "
                   "request, do not retell it")
    for h in EXISTING:
        for raw in ABSOLUTE.findall(found.get(h, "")):
            if not names_existing(raw.strip()):
                out.append(f"`## {h}` names a path that does not exist: {raw.strip()}")
    back = POINTS_BACK.search(text)
    if back:
        out.append(f"\"{back.group(0)}\" points at the conversation, which the next context will not have: say it here")
    if len(text) > MAX_CHARS:
        out.append(f"{len(text)} characters, over the {MAX_CHARS} that fit: point at files instead of copying them")
    return out


def _expand(text: str) -> list[str]:
    hit = BRACES.search(text)
    return [y for x in hit.group(1).split(",") for y in _expand(text[:hit.start()] + x + text[hit.end():])] if hit else [text]


def _exists(text: str) -> bool:
    try:
        return Path(text).expanduser().exists()
    except OSError:
        return False


def names_existing(raw: str) -> bool:
    if NOT_PATH.match(raw) or _exists(raw):
        return True
    if any(_exists(raw[:m.start()]) and Path(raw[:m.start()]).expanduser().is_file() for m in re.finditer(r"\s", raw)):
        return True
    pattern = PLACEHOLDER.sub("[0-9]*", RANGE.sub("*", glob.escape(raw)))
    return (pattern != glob.escape(raw) or "{" in raw) and any(glob.glob(os.path.expanduser(x)) for x in _expand(pattern))


def _records(transcript: Any) -> tuple[list[dict], bool]:
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL))
            lines = fh.read().decode("utf-8-sig", "replace").splitlines()
    except (OSError, TypeError):
        return [], False
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and not rec.get("isSidechain"):
            out.append(rec)
    return out, size <= TAIL


def refused(block: Any, calls: set) -> bool:
    return isinstance(block, dict) and block.get("tool_use_id") in calls and bool(
        block.get("is_error") or "not cleared" in _text(block.get("content")))


def read_session(transcript: Any, name: str | None = None) -> dict:
    records, whole = _records(transcript)
    said, tokens, turn, from_session, cleared, loading, clears = [], 0, "", False, False, False, set()
    own = ("self", (key() if name is None else name) or "self")
    ended, runs, helper, nudged, other = False, set(), "", False, False
    for rec in records:
        if rec.get("type") in ("user", "assistant"):
            ended = False
        elif rec.get("type") == "system" and rec.get("subtype") == "stop_hook_summary":
            ended = not rec.get("hookErrors")
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = msg.get("content")
        stamp = str(rec.get("timestamp") or "")
        if rec.get("type") == "attachment":
            att = rec.get("attachment") if isinstance(rec.get("attachment"), dict) else {}
            origin = att.get("origin") if isinstance(att.get("origin"), dict) else {}
            if att.get("type") == "queued_command" and isinstance(att.get("prompt"), str):
                said.append(att["prompt"])
                if origin.get("kind") == "human":
                    turn, from_session, cleared, loading, helper, nudged = stamp, False, False, False, "", False
                    other = True
            elif att.get("type") == "hook_additional_context" and att.get("hookEvent") == "SessionStart":
                said.append(_text(att.get("content")) if not isinstance(att.get("content"), list)
                            else "\n".join(str(c) for c in att["content"]))
        elif rec.get("type") == "user" and (not rec.get("isMeta") or rec.get("turnOrigin") == "peer") and not (
                isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content)):
            words = _text(content)
            said.append(words)
            origin = rec.get("turnOrigin")
            if rec.get("isCompactSummary") or origin == "task_notification":
                continue
            turn, cleared, loading, helper, nudged = stamp, False, False, "", False
            from_session = origin in FROM_SESSION and bool(BRIEF.match(words) or "<cross-session-message" in words)
            other = LOAD_OPENS not in words
        elif rec.get("type") == "user" and isinstance(content, list):
            if any(refused(c, clears) for c in content):
                cleared = loading = False
            for c in content:
                busy = BUSY.search(_text(c.get("content"))) if isinstance(c, dict) and c.get("tool_use_id") in runs else None
                helper, nudged = (busy.group(1), False) if busy else (helper, nudged)
        elif rec.get("type") == "assistant":
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
            tokens = sum(int(usage.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                          "cache_creation_input_tokens")) or tokens
            for c in (content if isinstance(content, list) else []):
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    if c.get("name") == CLEAR_TOOL and (c.get("input") or {}).get("session_id") in own:
                        cleared = True
                        clears.add(c.get("id"))
                    loading = loading or (cleared and c.get("name") == RUN_TOOL)
                    if c.get("name") == RUN_TOOL:
                        runs.add(c.get("id"))
                    nudged = nudged or bool(helper and c.get("name") == SEND_TOOL
                                            and (c.get("input") or {}).get("session_id") == helper)
    return {"seen": _norm("\n".join(said)) if whole and records else None, "tokens": tokens, "turn": turn,
            "from_session": from_session, "cleared": cleared, "loading": loading, "ended": ended,
            "helper": helper, "nudged": nudged, "other": other}


def _epoch(stamp: str) -> float:
    try:
        return _dt.datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def stale(file: Path, session: dict) -> bool:
    return file.stat().st_mtime < _epoch(session["turn"])


def fresh_problems(file: Path, session: dict) -> list[str]:
    if not file.is_file():
        return [f"there is no handoff at {file}"]
    if stale(file, session):
        return [f"the handoff at {file} is older than the last message this session received: write it again"]
    return problems(read_text(file), session["seen"])


def record_size(file: Path, tokens: int) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    file.with_suffix(".size").write_text(str(tokens), encoding="utf-8")


def reload_allowed() -> bool:
    try:
        return {RUN_TOOL, SEND_TOOL} <= set(json.loads(read_text(claude_home() / "settings.json") or "{}")["permissions"]["allow"])
    except (ValueError, KeyError, TypeError):
        return False


def at_stop(payload: dict) -> str | None:
    name = key()
    if os.environ.get("CLAUDE_CODE_CHILD_SESSION") != "1" or not name:
        return None
    session = read_session(payload.get("transcript_path"))
    file = path_for(name)
    if not (session["cleared"] and read_text(file.with_suffix(".size")) == "0"):
        record_size(file, session["tokens"])
    if not session["cleared"] and read_text(file.with_suffix(".cleared")).endswith(" allowed"):
        file.with_suffix(".cleared").unlink(missing_ok=True)
    rounds = file.with_suffix(".rounds")
    if session["other"]:
        rounds.unlink(missing_ok=True)
    alone = int(read_text(rounds) or 0)
    reload = reload_allowed() and alone < ALONE_ROUNDS
    if (reload and session["cleared"] and not session["loading"]
            and read_text(file.with_suffix(".load")) != session["turn"]):
        file.with_suffix(".load").write_text(session["turn"], encoding="utf-8")
        return (f"this session is cleared when this turn ends, and nothing reaches it again until a message does. "
                f"Before stopping: {RELOAD}, then give your report again as the last message, in full.")
    if reload and session["cleared"] and session["helper"] and not session["nudged"]:
        return (f"the reload helper was already running in {session['helper']} and may end before this clear. Before "
                f"stopping: call the tool `{SEND_TOOL}` with session_id `{session['helper']}` and message `{AGAIN}`, then "
                "give your report again as the last message, in full.")
    if session["tokens"] < AT_TOKENS or not session["from_session"]:
        return None
    asked = file.with_suffix(".asked")
    if read_text(asked) == session["turn"]:
        return None
    asked.write_text(session["turn"], encoding="utf-8")
    wrong = fresh_problems(file, session)
    if not wrong and session["cleared"]:
        return None
    if reload:
        rounds.write_text(str(alone + 1), encoding="utf-8")
    todo = f"write the handoff to {file}. {HOW} Then " if wrong else f"the handoff at {file} passes; "
    return (f"sub-session hand-off: this context holds {session['tokens']:,} tokens, over the {AT_TOKENS:,} a "
            f"sub-session may carry into its next message. Before stopping: {todo}call the tool `{CLEAR_TOOL}` with "
            "session_id `self` (the clear happens after this turn; your next message starts from the handoff only), "
            + (f"then {RELOAD}, " if reload else WAITS if alone >= ALONE_ROUNDS else "")
            + "then give your report again as the last message, in full.")


def stop_reason(root: Path, payload: dict) -> str | None:
    try:
        return at_stop(payload)
    except Exception as exc:
        if (root / STATE_DIR).is_dir():
            log_event(root, "hook_error", event="stop", error=f"handoff: {type(exc).__name__}: {exc}"[:300])
        return None


def before_clear(payload: dict) -> str | None:
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    target = str(tool_input.get("session_id") or "")
    mine = key()
    own = target in ("self", mine)
    if own and not mine:
        return None
    file = path_for(mine if own else flat(target))
    session = read_session(payload.get("transcript_path")) if own else {"turn": "", "seen": None}
    wrong = fresh_problems(file, session)
    if not wrong:
        if own:
            record_size(file, 0)
            file.with_suffix(".cleared").write_text(f"{file.stat().st_mtime_ns} allowed", encoding="utf-8")
        return None
    who = "this session" if own else f"the session {target}"
    return (f"a clear drops everything {who} knows, so it needs a handoff file first: " + "; ".join(wrong[:6]) + ". "
            + (f"Write {file}. " if own else f"Have that session write {file} (or write it from its report). ")
            + "Then call the clear again" + (f"; then, {RELOAD}. " if own and reload_allowed() else ". ") + HOW)


def pre_clear(root: Path, payload: dict, config: dict | None = None) -> int:
    try:
        why = before_clear(payload)
    except Exception as exc:
        why = f"the handoff check failed ({type(exc).__name__}: {exc}), so the clear was refused; tell the owner."
    return hook_deny(why, 1900) if why else 0


def before_message(payload: dict) -> str | None:
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    target = str(tool_input.get("to") or tool_input.get("session_id") or "")
    file = path_for(flat(target))
    size = file.with_suffix(".size")
    held = read_text(size).strip()
    if not held.isdecimal() or int(held) < AT_TOKENS:
        return None
    told = file.with_suffix(".told")
    stopped = str(size.stat().st_mtime_ns)
    if read_text(told) == stopped:
        return None
    note, reported, clears = f"you started ({target}) finished a turn", False, set()
    for rec in _records(payload.get("transcript_path"))[0]:
        content = (rec.get("message") or {}).get("content")
        blocks = [c for c in content if isinstance(c, dict)] if isinstance(content, list) else []
        if rec.get("type") == "assistant":
            clears.update(c.get("id") for c in blocks if c.get("type") == "tool_use" and c.get("name") == CLEAR_TOOL
                          and (c.get("input") or {}).get("session_id") == target)
        elif rec.get("type") == "user":
            ran = any(c.get("tool_use_id") in clears and not refused(c, clears) for c in blocks)
            reported = not ran and (reported or note in _text(content))
    if not reported:
        return None
    told.write_text(stopped, encoding="utf-8")
    return (f"the session {target} holds {int(held):,} tokens after its last turn and was not cleared; every model "
            "call it makes for this message reads them again. If this message starts a new part: write its handoff to "
            f"{file} from its report and your brief (headings `## Goal` with the request quoted word for word, "
            "`## Done`, `## State`, `## Decisions`, `## Failed`, `## Next`, `## Unknown`; paths under Done and State in "
            f"backticks, absolute and existing; at most {MAX_CHARS} characters), call `{CLEAR_TOOL}` on it, then send "
            "the part: it starts from the handoff only. If it corrects or answers the part it just reported, send the "
            "same message again: it passes.")


def pre_message(root: Path, payload: dict, config: dict | None = None) -> int:
    why = before_message(payload)
    return hook_deny(why, 1900) if why else 0


def at_end(payload: dict) -> None:
    file = path_for(key())
    if not key() or not file.is_file():
        return
    session = read_session(payload.get("transcript_path"))
    if stale(file, session):
        os.replace(file, file.with_suffix(".stale.md"))
    elif session["cleared"]:
        file.with_suffix(".cleared").write_text(str(file.stat().st_mtime_ns), encoding="utf-8")


SAY = ("Open your reply to the next message with one line for the owner: that this session was cleared, what you started "
       "from (the handoff or the earlier conversation, with its time) and where the work stands.")


def _cut(text: str, most: int) -> str:
    text = text.strip()
    return text if len(text) <= most else text[:most] + " [cut here; the rest is in the file]"


def pointer(log: str) -> str | None:
    from lib.hooks_session import last_assistant_text
    asks = [e["text"] for e in session_events(Path(log)) if e["kind"] == "owner"][-KEPT_ASKS:]
    answer = last_assistant_text({"transcript_path": log})
    if not asks and not answer.strip():
        return None
    parts = [f"A message you were given:\n{_cut(a, ASK_CHARS)}" for a in asks]
    parts += [f"Your last answer:\n{_cut(answer, ANSWER_CHARS)}"] if answer.strip() else []
    return ("This session was cleared without a handoff; nothing from before is in your context. The conversation "
            f"before the clear is in `{log}`, one JSON record per line. The last messages you were given there, oldest "
            "first, and your last answer follow. If the next message continues that work, read the end of that file "
            "before acting and do not ask the owner to explain it again; if it is about something else, do that. "
            + SAY + "\n\n" + "\n\n".join(parts))


def after_clear(payload: dict) -> str | None:
    if os.environ.get(NESTED_ENV) or not key():
        return None
    file = path_for(key())
    now = str(payload.get("transcript_path") or "")
    log = file.with_suffix(".log")
    earlier = read_text(log) if now else ""
    if now and now != earlier:
        file.parent.mkdir(parents=True, exist_ok=True)
        log.write_text(now, encoding="utf-8")
    if str(payload.get("source") or "") not in ("clear", "startup"):
        return None
    if file.with_suffix(".size").is_file():
        record_size(file, 0)
    old = file.with_suffix(".stale.md")
    pick = file if file.is_file() else old if old.is_file() else None
    if pick is None:
        return pointer(earlier) if earlier and now != earlier else None
    text = read_text(pick)
    written = _dt.datetime.fromtimestamp(pick.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    os.replace(pick, file.with_suffix(".used.md"))
    if pick is old:
        return ("This session was cleared; nothing from before is in your context. The handoff below was written "
                f"{written}, BEFORE the session's last messages: it records an earlier part and is not current. Say so "
                f"and ask what came after before acting on its Next.\n\n{text}")
    return ("This session was cleared at a boundary; nothing else from before is in your context. Its handoff, written "
            f"{written}, follows. If the next message continues this work, start from the handoff; if it is about "
            f"something else, do that and leave the handoff's Next alone. {SAY}\n\n{text}")


def turn_ended(file: Path) -> bool:
    log = read_text(file.with_suffix(".log")).strip()
    session = read_session(log, file.stem) if log else {}
    return bool(session.get("cleared") and session.get("ended"))


def waiting(wait_s: float = 0.0) -> tuple[list[str], bool]:
    until = time.time() + wait_s
    while True:
        ready, pending = [], False
        for file in sorted((Path.home() / STATE_DIR / "handoffs").glob("*.md")):
            try:
                at = file.stat()
            except OSError:
                continue
            stamp = str(at.st_mtime_ns)
            if "." in file.stem or time.time() - at.st_mtime > LOAD_WITHIN_S or read_text(file.with_suffix(".sent")) == stamp:
                continue
            state = read_text(file.with_suffix(".cleared"))
            if state == stamp or state == f"{stamp} allowed" and turn_ended(file):
                ready.append((file, stamp))
            elif state == f"{stamp} allowed":
                pending = True
        if ready or not pending or time.time() >= until:
            break
        time.sleep(2)
    if ready and wait_s:
        time.sleep(SETTLE_S)
    for file, stamp in ready:
        file.with_suffix(".sent").write_text(stamp, encoding="utf-8")
    return [file.stem for file, _ in ready], pending


def cmd_handoffs(args: Any) -> int:
    ready, pending = waiting(float(getattr(args, "wait", None) or 0))
    print("\n".join([*ready, *(["PENDING"] if pending else []), "MESSAGE:", LOAD]))
    return 0


def count_compaction(payload: dict) -> None:
    if str(payload.get("source") or "") != "compact" or os.environ.get(NESTED_ENV) or not key():
        return
    log = Path.home() / STATE_DIR / "compactions.jsonl"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": _dt.datetime.now().isoformat(timespec="seconds"),
                             "last_call_tokens": read_session(payload.get("transcript_path"))["tokens"],
                             "session": key()}) + "\n")


def start_context(payload: dict, rest: str | None) -> int:
    count_compaction(payload)
    text ="\n\n".join(t for t in (after_clear(payload), rest) if t)
    return hook_context(text, "SessionStart") if text else 0
