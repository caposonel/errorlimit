from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any

from lib.claude_runs import billing_problem, claude_binary, extract_json, strip_billing_env
from lib.core import is_initialized, load_rules_file, log_event
from lib.integrity import NESTED_ENV

TAIL = 16_000_000
BUDGET = 40_000
PER_SOURCE = 12_000
MIN_MESSAGE = 200
DEFAULT_MODEL = "sonnet"
RULES_FILE = Path(".claude") / "draft_rules.json"
KINDS = ("contradicted", "absent_but_present")
PEER = re.compile(r"<cross-session-message\b([^>]*)>(.*?)</cross-session-message>", re.S)
NOT_OWNER = ("<", "This session is being continued", "Background (from the session", "Caveat:", "[Request interrupted",
             "Another Claude session sent a message:", "Stop hook feedback:")
TERM = re.compile(r"\b(?:[A-Z]{2}|[0-9][A-Z]|[A-Z][0-9])-[A-Z0-9]{3,4}\b|\b[A-Z]{2}\s?\d{3,4}\b|\b[A-Z][a-zA-Z]{3,}\b"
                  r"|[֐-׿]{4,}")
SYSTEM = ("You check one message an assistant wrote to its owner against the sources the assistant had read in its "
          "session. Report only clear errors a careful colleague would point out, each backed by a quote from a source. "
          "Answer with a JSON array only.")
ASK = """Report, as a JSON array, only these:
1. "contradicted": a statement in the message that a source contradicts.
2. "absent_but_present": the message says something is missing, not there, not on file or never arrived, and a source shows it.
Do not report style, tone, wording, length, scope, judgement calls, plans, or things the sources do not mention. When two sources disagree, the newer one counts. Report nothing you are unsure of.
Each item: {"kind": ..., "message_quote": "...", "source": "S<number>", "source_quote": "...", "why": "one sentence"}.
Return [] when there is nothing."""


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def session_events(transcript: Path, tail: int = TAIL) -> list[dict]:
    try:
        with open(transcript, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - tail))
            lines = fh.read().decode("utf-8-sig", "replace").splitlines()
    except OSError:
        return []
    events: list[dict] = []
    tools: dict[str, dict] = {}
    seen: set[str] = set()
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if not isinstance(rec, dict) or rec.get("isSidechain") or rec.get("uuid") in seen:
            continue
        if rec.get("uuid"):
            seen.add(rec["uuid"])
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content = msg.get("content")
        ts = str(rec.get("timestamp") or "")
        if rec.get("type") == "assistant" and isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    tools[c.get("id")] = c
        elif rec.get("type") == "user" and isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            for c in content:
                if isinstance(c, dict) and c.get("type") == "tool_result":
                    tool = tools.get(c.get("tool_use_id")) or {}
                    inp = tool.get("input") if isinstance(tool.get("input"), dict) else {}
                    what = str(inp.get("description") or inp.get("file_path") or inp.get("command") or "")[:160]
                    events.append({"kind": "result", "ts": ts, "tool": f"{tool.get('name', '?')}: {what}",
                                   "text": _text(c.get("content")), "name": tool.get("name"), "input": inp,
                                   "error": bool(c.get("is_error")), "id": c.get("tool_use_id")})
        elif rec.get("type") == "user" and (peer := PEER.search(_text(content))):
            sender = re.search(r'from-name="([^"]*)"', peer.group(1))
            events.append({"kind": "result", "ts": ts, "text": peer.group(2).strip(), "name": "SendMessage", "input": {},
                           "tool": f"a message from the session {sender.group(1) if sender else '?'}"})
        elif rec.get("type") == "user" and not rec.get("isMeta") and not rec.get("isCompactSummary"):
            words = re.sub(r"<system-reminder>.*?</system-reminder>", "", _text(content), flags=re.S).strip()
            if words and not words.startswith(NOT_OWNER):
                events.append({"kind": "owner", "ts": ts, "text": words})
    return events


def packet(events: list[dict], message: str, budget: int = BUDGET) -> tuple[str, dict[str, dict]]:
    owners = [i for i, e in enumerate(events) if e["kind"] == "owner"]
    start = owners[-1] if owners else 0
    terms = {m.group(0).lower() for m in TERM.finditer(message)}
    ranked = []
    for i, e in enumerate(events):
        if e["kind"] == "result" and len(e["text"]) >= 40:
            low = e["text"].lower()
            ranked.append((i > start, sum(1 for w in terms if w in low), i))
    ranked.sort(reverse=True)
    chosen, used = [], 0
    for current, score, i in ranked:
        body = events[i]["text"][:PER_SOURCE]
        if (current or score) and used + len(body) <= budget:
            chosen.append(i)
            used += len(body)
    sources = {f"S{i}": {**events[i], "text": events[i]["text"][:PER_SOURCE]} for i in sorted(chosen)}
    shown = "\n\n".join(f"[{label}] ({s['ts'][5:16]} UTC; {s['tool']})\n{s['text']}" for label, s in sources.items())
    said = "\n\n".join(f"({events[i]['ts'][5:16]} UTC) {events[i]['text'][:1500]}" for i in owners[-3:])
    return (f"OWNER'S LAST MESSAGES:\n{said}\n\nASSISTANT'S MESSAGE:\n{message}\n\nSOURCES:\n{shown}\n\n{ASK}",
            sources)


def _norm(text) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[*`]", "", str(text or ""))).strip().lower()


def verified(found, message: str, sources: dict[str, dict]) -> list[dict]:
    out = []
    for f in found if isinstance(found, list) else []:
        if not isinstance(f, dict) or f.get("kind") not in KINDS:
            continue
        mine, theirs = _norm(f.get("message_quote")), _norm(f.get("source_quote"))
        label = "S" + re.sub(r"\D", "", str(f.get("source") or ""))
        source = sources.get(label) or {}
        if mine and theirs and mine in _norm(message) and theirs in _norm(source.get("text")):
            out.append({**f, "source": f"the output of {source['tool']} ({source['ts'][5:16]} UTC)"})
    return out


def ask(root: Path, prompt: str, model: str, timeout_s: int = 300, system: str = SYSTEM) -> tuple[object, dict]:
    exe = claude_binary()
    if exe is None:
        return None, {"error": "claude not found"}
    env = strip_billing_env(dict(os.environ))
    env[NESTED_ENV] = "1"
    problem = billing_problem(exe, env, root)
    if problem:
        return None, {"error": problem[:200]}
    cmd = [exe, "-p", "--model", model, "--tools", "", "--safe-mode", "--strict-mcp-config", "--output-format", "json",
           "--no-session-persistence", "--max-turns", "1", "--system-prompt", system]
    try:
        cp = subprocess.run(cmd, cwd=str(root), env=env, input=prompt, capture_output=True, text=True,
                            encoding="utf-8", errors="replace", timeout=timeout_s)
        data = json.loads(cp.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return None, {"error": f"{type(exc).__name__}: {exc}"[:200]}
    meta = {"cost": data.get("total_cost_usd"), "error": None if not data.get("is_error") else str(data.get("result"))[:200]}
    return extract_json(data.get("result") if isinstance(data.get("result"), str) else ""), meta


def review(root: Path, transcript: Path, message: str, model: str) -> tuple[list[dict], dict]:
    events = session_events(transcript)
    owners = [i for i, e in enumerate(events) if e["kind"] == "owner"]
    read_now = any(e["kind"] == "result" for e in events[(owners[-1] if owners else 0):])
    if len(message) < MIN_MESSAGE or not read_now:
        return [], {"skipped": "short message" if len(message) < MIN_MESSAGE else "nothing read this turn"}
    prompt, sources = packet(events, message)
    started = time.monotonic()
    found, meta = ask(root, prompt, model)
    kept = verified(found, message, sources)
    meta.update(secs=round(time.monotonic() - started, 1), sources=len(sources),
                found=len(found) if isinstance(found, list) else None, kept=len(kept))
    return kept, meta


def load_rules(root: Path) -> dict | None:
    return load_rules_file(root, RULES_FILE)[0]


def at_stop(root: Path, payload: dict, message: str) -> str | None:
    model = (load_rules(root) or {}).get("second_reader", DEFAULT_MODEL)
    path = payload.get("transcript_path")
    if not model or not path:
        return None
    kept, meta = review(root, Path(path), message, str(model))
    if is_initialized(root):
        log_event(root, "second_reader", model=model, **meta)
    if not kept:
        return None
    shown = "; ".join(f"\"{f['message_quote'][:160]}\" against {f['source']}: \"{f['source_quote'][:200]}\""
                      + (f" ({str(f.get('why'))[:160]})" if f.get("why") else "") for f in kept[:4])
    return (f"second reader ({model}), the last message: {len(kept)} statement(s) a source read in this session "
            f"contradicts: {shown}. Open the source again and check; fix the message, or tell the owner which "
            "statement stands and why.")


def guarded(root: Path, where: str, fn: Any, *args: Any) -> str | None:
    try:
        return fn(*args)
    except Exception as exc:
        log_event(root, "hook_error", event=where, error=f"second reader: {type(exc).__name__}: {exc}"[:300])
        return None
