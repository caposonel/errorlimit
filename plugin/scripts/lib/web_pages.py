from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from lib.core import STATE_DIR, emit_json, log_event

SEARCH = ("WebSearch", "web_search_exa")
FETCH = ("WebFetch", "web_fetch_exa")
SHELL = ("Bash", "PowerShell")
TAIL = 16_000_000
ROOM = 900
URL = re.compile(r"https?://[^\s\"'<>\\)\]}|]+")
DOWNLOAD = re.compile(r"\b(curl|wget|Invoke-WebRequest|iwr)\s")
LOCAL = re.compile(r"^(localhost|127\.|0\.0\.0\.0|\[::1\]|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|[^/]*\.(local|test|"
                   r"localhost)(:|/|$))")
NOT_OWNER = ("<system-reminder", "<task-notification", "<agent-message", "<cross-session-message",
             "<side-sessions-event", "<ci-monitor-event", "<local-command", "<bash-", "<user-prompt-submit-hook",
             "This session is being continued", "Background (from the session", "Caveat:", "[Request interrupted",
             "Stop hook feedback", "Another Claude session", "Base directory for this skill")
SENT_BACK = "Stop hook feedback"
GONE = re.compile(r"HTTP (404|410)|ENOTFOUND|EAI_AGAIN|CRAWL_NOT_FOUND")
RETURNED = re.compile(r"The server returned HTTP ([345]\d\d)|served with HTTP status ([45]\d\d)|REDIRECT DETECTED"
                      r"|responded with a file download|Error fetching \S+ (CRAWL_\w+)|net::ERR\w+")
RAISED = re.compile(r"HTTP [45]\d\d|status code [45]\d\d|timeout of \d+ms|maxContentLength|ECONNRE\w+|ENOTFOUND|EAI_AGAIN"
                    r"|self.signed certificate|certificate has expired|unable to verify the first certificate"
                    r"|socket hang up|CRAWL_\w+|net::ERR\w+")
MOVED = re.compile(r"Redirect URL[^:\n]*:\s*(\S+)")
UNREADABLE = re.compile(r"raw binary of a PDF|compressed PDF binary|PDF[^.\n]{0,80}(isn't|is not|not) readable text", re.I)
CUT = re.compile(r"final (\d+) characters were not read")
SAVED = re.compile(r"webfetch-[\w-]+\.pdf")
UNREAD = re.compile(r"not read|not opened|could ?n[o']t|cannot|can't|unable|blocked|failed|did not open|\b40[13]\b", re.I)
ROUTES = (
    (re.compile(r"maxContentLength"), "too large for this fetch tool"),
    (re.compile(r"REDIRECT"), "moved: fetch the address the tool named"),
    (re.compile(r"file download"), "a file, not a page: fetch it and read the saved file"),
    (re.compile(r"PDF"), "came back as raw PDF bytes: read the file the fetch tool saved"),
)


def norm(url: str) -> str:
    url = unquote(url.split("#")[0]).rstrip("/.,;:")
    m = re.match(r"(?:https?://)?([^/]+)(.*)", url)
    return (m.group(1).lower().removeprefix("www.") + m.group(2)) if m else url


def _text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _records(path: Path, tail: int = TAIL) -> list[dict]:
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - tail))
            lines = fh.read().decode("utf-8-sig", "replace").splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("type") in ("user", "assistant"):
            out.append(rec)
    return out


def _why(text: str, error: bool) -> str:
    head = text[:1500]
    if error:
        found = RAISED.search(head)
        return found.group(0) if found else "error"
    found = RETURNED.search(head[:400])
    if found:
        code = found.group(1) or found.group(2)
        return f"HTTP {code}" if code else found.group(3) or found.group(0)
    if "%PDF-" in text[:3000] or (len(text) < 3000 and UNREADABLE.search(text)):
        return "raw PDF bytes"
    return ""


def _address(given: dict) -> str:
    url = str(given.get("url") or "")
    return norm(url) if re.match(r"https?://|www\.", url) else ""


def _calls(name: str, given: dict) -> list[tuple[str, str]]:
    short = name.split("__")[-1]
    if short in SEARCH:
        return [("search", "")]
    if short in FETCH:
        urls = given.get("urls") if isinstance(given.get("urls"), list) else [given.get("url")]
        return [("fetch", norm(str(u))) for u in urls if u]
    if short.endswith("navigate") or short == "preview_start":
        return [("browser", _address(given))] if _address(given) else []
    if short == "browser_batch":
        return [("browser", _address(a["input"])) for a in given.get("actions") or []
                if isinstance(a, dict) and str(a.get("name", "")).endswith("navigate")
                and isinstance(a.get("input"), dict) and _address(a["input"])]
    if short in SHELL and DOWNLOAD.search(str(given.get("command") or "")):
        return [("shell", norm(u)) for u in URL.findall(str(given.get("command")))][:5]
    return []


def _part(result: str, url: str, many: bool) -> str | None:
    if not many:
        return result
    for piece in re.split(r"(?=\[navigate\]|Error fetching |\n# )", result):
        if url in norm(piece) or url in unquote(piece):
            return piece
    return None


def events(path: Path, since: str = "") -> tuple[list[dict], str, str]:
    found: list[dict] = []
    waiting: dict[str, tuple[str, list[tuple[str, str]], str]] = {}
    started, told, first = since, "", ""
    for rec in _records(path):
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        content, ts = msg.get("content"), str(rec.get("timestamp") or "")
        first = first or ts
        if rec.get("type") == "assistant" and isinstance(content, list):
            for c in content:
                if not (isinstance(c, dict) and c.get("type") == "tool_use" and isinstance(c.get("input"), dict)):
                    continue
                saved = SAVED.search(json.dumps(c["input"]))
                calls = [("saved", saved.group(0))] if saved else _calls(str(c.get("name") or ""), c["input"])
                if calls:
                    waiting[c.get("id")] = (str(c.get("name") or "").split("__")[-1], calls, ts)
        elif rec.get("type") == "user" and isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content):
            for c in content:
                call = waiting.pop(c.get("tool_use_id"), None) if isinstance(c, dict) else None
                if not call:
                    continue
                tool, calls, asked = call
                result = _text(c.get("content"))
                for kind, url in calls:
                    if kind == "search":
                        found.append({"kind": kind, "ts": asked, "links": sorted({norm(u) for u in URL.findall(result)})})
                        continue
                    if kind == "saved":
                        found += [] if c.get("is_error") else [{"kind": kind, "ts": asked, "file": url}]
                        continue
                    part = _part(result, url, len(calls) > 1)
                    why = "no result for this address" if part is None else _why(part, bool(c.get("is_error")))
                    cut = CUT.search((part or "")[:1200])
                    moved = MOVED.search(part or "") if "REDIRECT" in why else None
                    found.append({"kind": kind, "ts": asked, "tool": tool, "url": url, "why": why,
                                  "cut": int(cut.group(1)) if cut else 0, "moved": norm(moved.group(1)) if moved else ""})
        elif rec.get("type") == "user" and not rec.get("isMeta") and not rec.get("isCompactSummary"):
            words = re.sub(r"<system-reminder\b.*?</system-reminder>", "", _text(content), flags=re.S).strip()
            picture = isinstance(content, list) and any(isinstance(c, dict) and c.get("type") == "image" for c in content)
            if words.startswith(SENT_BACK):
                told += words
            elif not since and not rec.get("isSidechain") and ((words and not words.startswith(NOT_OWNER)) or picture):
                started, found, told = ts, [], ""
    started = started or first
    return [e for e in found if e["ts"] >= started], started, told


def _older(log: Path, started: str) -> bool:
    try:
        return log.stat().st_mtime < datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
    except (OSError, ValueError):
        return False


def turn(transcript: Path) -> tuple[list[dict], str]:
    found, started, told = events(transcript)
    folder = transcript.with_suffix("") / "subagents"
    if started and folder.is_dir():
        for log in folder.rglob("*.jsonl"):
            if not _older(log, started):
                found += events(log, started)[0]
    return sorted(found, key=lambda e: e["ts"]), told


def ledger(found: list[dict]) -> dict:
    pages: dict[str, list[dict]] = {}
    for e in found:
        if e["kind"] in ("fetch", "browser") and not LOCAL.match(e["url"]):
            pages.setdefault(e["url"], []).append(e)
    links = {u for e in found if e["kind"] == "search" for u in e["links"]}
    opened = {u for u, tries in pages.items() if any(not t["why"] for t in tries)}
    shell = {e["url"] for e in found if e["kind"] == "shell" and not e["why"] and not LOCAL.match(e["url"])}
    another = opened | shell
    another |= {norm(u.split("/", 3)[3]) for u in another if u.startswith("web.archive.org/web/") and u.count("/") > 2}
    bare = {u.split("?")[0] for u in another}
    files = {e["file"] for e in found if e["kind"] == "saved"}
    not_read, gone, pdfs = [], [], 0
    for url, tries in pages.items():
        last = tries[-1]
        if url in another or ("?" not in url and url in bare) or any(t["moved"] in another for t in tries):
            continue
        if last["why"] == "raw PDF bytes":
            pdfs += 1
            if pdfs <= len(files):
                opened.add(url)
                continue
        (gone if GONE.search(last["why"]) else not_read).append(
            {"url": url, "why": last["why"], "tools": sorted({t["tool"] for t in tries})})
    return {"searches": sum(1 for e in found if e["kind"] == "search"), "links": len(links),
            "links_opened": len(links & (opened | shell)), "opened": len(opened), "shell": len(shell - opened),
            "not_read": not_read, "gone": gone,
            "cut": [(e["url"], e["cut"]) for e in found if e.get("cut")]}


def line(book: dict) -> str:
    parts = [f"{book['searches']} searches gave {book['links']} links, {book['links_opened']} of them opened",
             f"{book['opened']} pages read"]
    if book["shell"]:
        parts.append(f"{book['shell']} more fetched by a shell command")
    if book["not_read"]:
        parts.append(f"{len(book['not_read'])} pages not read")
    if book["gone"]:
        parts.append(f"{len(book['gone'])} pages gone (404)")
    if book["cut"]:
        parts.append(f"{len(book['cut'])} pages cut short ({sum(n for _, n in book['cut']):,} characters never read)")
    return "web this turn: " + "; ".join(parts)


def named(url: str, message: str) -> bool:
    return any(url.lower() in unquote(row).lower() and UNREAD.search(row) for row in message.splitlines())


def route(page: dict) -> str:
    for pattern, how in ROUTES:
        if pattern.search(page["why"]):
            return "; " + how
    return ""


def at_stop(payload: dict, message: str) -> tuple[str | None, str]:
    path = payload.get("transcript_path")
    if not path or not Path(path).is_file():
        return None, ""
    found, told = turn(Path(path))
    book = ledger(found)
    if not (book["searches"] or book["opened"] or book["not_read"] or book["gone"]):
        return None, ""
    silent = [p for p in book["not_read"] if p["why"] != "error" and p["url"] not in unquote(told)
              and not (len(p["tools"]) > 1 and named(p["url"], message))]
    if not silent:
        return None, line(book)
    listed, left = "", len(silent)
    for p in silent:
        entry = f"{p['url']} ({p['why']} from {', '.join(p['tools'])}{route(p)})"
        if listed and len(listed) + len(entry) > ROOM:
            break
        listed, left = f"{listed}; {entry}" if listed else entry, left - 1
    return (f"{line(book)}. {len(silent)} page(s) failed to open and no second way was tried, or the answer does not "
            "name them as unread. Open each one another way now with tools this session already has (a second fetch "
            "tool or the browser); do not go around a refusal. Then answer again, and list every page that still "
            "cannot be read on its own line as \"Not read: <address>\" with what the answer lacks because of it. "
            f"Pages: {listed}{f'; and {left} more that failed the same way' if left else ''}."), line(book)


def guarded(root: Path, payload: dict, message: str) -> tuple[str | None, str]:
    try:
        return at_stop(payload, message)
    except Exception as exc:
        if (root / STATE_DIR).is_dir():
            log_event(root, "hook_error", event="stop", error=f"page check: {type(exc).__name__}: {exc}"[:300])
        return None, f"errorlimit: the page check failed ({type(exc).__name__}); web pages were not counted."


def shown(line: str, before: str = "") -> int:
    said = f"{before} {line}".strip()
    return emit_json({"systemMessage": said}) if said else 0
