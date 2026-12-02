from __future__ import annotations

import re
import tempfile
import time
from pathlib import Path

from lib import sources
from lib.core import (STANDING_RULES, STATE_DIR, _append_jsonl, append_metric, features_counts, hook_context, load_state,
                      log_event, now_iso, read_json, read_text, sha256_file, sha256_text, write_json)

REMINDER = re.compile(r"<system-reminder>.*?</system-reminder>", re.S)
NOT_OWNER = re.compile(r"\s*(?:<task-notification\b|<side-sessions-event\b|<ci-monitor-event\b|\[SYSTEM NOTIFICATION"
                       r"|<cross-session-message\b|<agent-message\b)")
QUOTED = Path(tempfile.gettempdir()) / "errorlimit-quoted"

FIELDS = ("means", "operations", "verify", "excludes")
PHASE_RULES = {"idle": (2,), "brief": (2,), "plan": (2,), "build": (2, 0), "verify": (2, 0), "accept": (2, 0)}


def phase_rules(phase: object) -> list[str]:
    return [STANDING_RULES[i] for i in PHASE_RULES.get(str(phase), range(len(STANDING_RULES)))]


def phase_lines(phase: object) -> list[str]:
    return ["Rules: " + " ".join(f"({i}) {rule}" for i, rule in enumerate(phase_rules(phase), 1))]

REGRESSION_RE = re.compile(r"(?<![a-z])(still|again|same)(?![a-z])", re.I)
DONE_RE = re.compile(r"^\W*(?:(?:ok(?:ay)?|yes|yeah|alright)[,.!:]?\s+)?(?:it\s+|that\s+|this\s+)?"
                     r"(?:done|works|worked|tested|test(?:ing)?\s+(?:was\s+|is\s+)?done)(?![a-z])", re.I)
CONTINUE_WORDS = ("continue", "go on", "go ahead", "next", "proceed", "keep going", "do it", "yes", "ok", "okay",
                  "sure", "go", "resume", "lets go", "let's go", "carry on")
STATUS_RE = re.compile(r"(?<![a-z])(?:what(?:'s| is| are)?\s+(?:next|left|the\s+status|(?:the\s+|our\s+)?next\s+steps?)"
                       r"|where\s+(?:are\s+we|do\s+things\s+stand|things\s+stand)|status|progress\s+so\s+far"
                       r"|next\s+steps?|what\s+did\s+we\s+(?:last\s+)?do|do\s+you\s+remember|recap|findings\s+so\s+far"
                       r"|explain\s+(?:the\s+)?findings|so\s+far)(?![a-z])", re.I)

REGRESSION_NOTE = ("If this message reports that a symptom is back or a fix never worked (a regression report): before "
                   "any edit, reproduce with a command or test, record it (`errorlimit ledger append --phase correction "
                   "--note \"<the symptom in the owner's words>\"`), then fix. Do not re-explain why it should have "
                   "worked. If it asks for something else, this note does not apply.")
DONE_NOTE = ("Record this as an owner acceptance: run `errorlimit accept` with the observation "
             "(`--observation \"<what the owner saw, in their words>\"`; if the message does not say what was "
             "observed, leave `--observation` out and state that you assumed the step was done with nothing "
             "observed); do not mark features as passing from this message; verification still runs.")
CONTINUE_NOTE = ("This reads as \"continue\": do the ledger's recorded next step (the session card shows it) and "
                 "nothing new; if no next step is recorded, take the step you last proposed, state which step you "
                 "assumed and do it.")
STATUS_NOTE = ("If this message asks where things stand (a status request): run `errorlimit status` "
               "(/errorlimit:status) and print its card verbatim; run no other tool first.")
NOTES = (("regression", REGRESSION_NOTE), ("done", DONE_NOTE), ("continue", CONTINUE_NOTE), ("status", STATUS_NOTE))
RETRY_RE = re.compile(r"(?<![a-z])(?:try|run|check|test|do|ask|start|look)(?:\s+(?:it|that|this|them))?\s+again(?![a-z])",
                      re.I)
STATUS_NOTE_MAX_WORDS = 12
RULE_RE = re.compile(r"(?<![a-z])(?:as|make|add|set|save|keep|write|create|want|need)\s(?:[^.!?\n]{0,60}?\s)?an?\s"
                     r"(?:[a-z]+\s)?rule(?![a-z])(?!\s+of\s+thumb)"
                     r"|(?<![a-z])(?:add|put|save|write)\s[^.!?\n]{0,40}?\s(?:to|in|into)\s(?:[a-z]+\s){1,2}rules(?![a-z])"
                     r"|(?:^|[.!?\n])\s*(?:[a-z]+\s)?rule\s*:", re.I)
RULE_NOTE = ("If the owner asks here for a standing rule: save it in the fewest words with `errorlimit rules add "
             "\"<the rule>\"` (`--everywhere` for every project).")
MAX_ENTRIES = 5
MATCH_MAX = 8
MATCH_CHARS = 500
KINDS = {
    "email": frozenset("email mail draft reply thread eml msg outlook inbox recipient cc bcc subject thank reminder "
                       "followup follow-up forward send".split()),
    "sheet": frozenset("sheet spreadsheet xlsx excel table column row cell tab csv".split()),
    "document": frozenset("pdf docx letter slide deck".split()),
}
MATCH_NOTE = "Rules you already have that match this request; apply them:"
OWNER_TESTS_RE = re.compile(r"(?<![a-z])i\s+changed\s+the\s+tests?(?![a-z])", re.I)


def accept_owner_tests(root: Path) -> list[str]:
    from lib.hooks_session import RETIRED, unexplained_tests
    files = unexplained_tests(root)
    failed = [rel for rel in files if not _append_jsonl(root / STATE_DIR / "promotions.jsonl", {
        "path": rel, "sha256": sha256_file(root / rel) or RETIRED, "at": now_iso(), "from": "owner, in chat"})]
    done = [rel for rel in files if rel not in failed]
    if files:
        log_event(root, "hook", event="owner-accepted-tests", files=done, failed=failed)
    return ([f"errorlimit: the owner's test changes are accepted as they are now: {', '.join(done)}. A later change "
             "to them is checked again."] if done else []) + \
           ([f"errorlimit: could not record {', '.join(failed)} in {STATE_DIR}/promotions.jsonl; ask the owner to "
             "send the reply again."] if failed else [])



def vocabulary_blocks(root: Path) -> list[tuple[str, str]]:
    blocks: list[tuple[str, str]] = []
    term, body = None, []
    for line in read_text(root / ".claude" / "vocabulary.md").splitlines():
        m = re.match(r"^##\s+(.+?)\s*$", line)
        if m:
            if term:
                blocks.append((term, "\n".join(body).strip()))
            term, body = m.group(1).strip(), []
        elif term is not None:
            body.append(line)
    if term:
        blocks.append((term, "\n".join(body).strip()))
    return blocks


def vocabulary_fields(body: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in body.splitlines():
        m = re.match(r"^\s*[-*]\s*(means|operations|verify|excludes)\s*:\s*(.*)$", line, re.I)
        if m:
            out[m.group(1).lower()] = m.group(2).strip()
    return out


def aliases(heading: str) -> list[str]:
    return [a.strip() for a in re.split(r"\s*(?:/|,)\s*", heading) if a.strip() and not a.strip().startswith("<")]


def matching_vocabulary(root: Path, prompt: str) -> list[tuple[str, str]]:
    spaced = re.sub(r"[\s_-]+", " ", prompt.lower())
    joined = re.sub(r"[_-]+", "", prompt.lower())
    out = []
    for term, body in vocabulary_blocks(root):
        for alias in aliases(term):
            a_spaced = re.sub(r"[\s_-]+", " ", alias.lower()).strip()
            a_joined = re.sub(r"[\s_-]+", "", alias.lower())
            rx = r"(?<![a-z0-9])%s(?:s|es|ed|d|ing)?(?![a-z0-9])"
            if re.search(rx % re.escape(a_spaced), spaced) or re.search(rx % re.escape(a_joined), joined):
                out.append((term, body))
                break
    return out[:MAX_ENTRIES]



def kinds_of(text: str) -> set[str]:
    words = {re.sub(r"(?:ing|ed|es|s)$", "", w) for w in re.findall(r"[a-z][a-z-]*", text.lower())}
    words |= {re.sub(r"(?:ies)$", "y", w) for w in re.findall(r"[a-z]+", text.lower())}
    return {kind for kind, family in KINDS.items() if words & family}


def matching_rules(root: Path, prompt: str) -> list[str]:
    from lib.curate import claude_home
    from lib.rule_files import sources
    asked = kinds_of(prompt)
    if not asked:
        return []
    found = [f"- ({s['label']}) {item[:MATCH_CHARS]}" for s in sources(claude_home(), root)
             if s.get("path") and s.get("scope") == "always" for item in s["items"] if kinds_of(item) & asked]
    return found[:MATCH_MAX]


def rules_note(root: Path, prompt: str, payload: dict | None = None) -> list[str]:
    found = first_time(payload or {}, matching_rules(root, prompt))
    return [MATCH_NOTE, *found] if found else []


def owner_words(prompt: str) -> str:
    text = REMINDER.sub("", prompt).strip()
    return "" if NOT_OWNER.match(text) else text


def _quoted_file(payload: dict) -> Path | None:
    key = str(payload.get("transcript_path") or payload.get("session_id") or "")
    return QUOTED / f"{sha256_text(key)[:16]}.json" if key else None


def first_time(payload: dict, items: list[str]) -> list[str]:
    path = _quoted_file(payload)
    if path is None or not items:
        return items
    seen = set(read_json(path, []) or [])
    new = [item for item in items if sha256_text(item)[:16] not in seen]
    if new:
        write_json(path, sorted(seen | {sha256_text(item)[:16] for item in new}))
    return new


def forget_quoted(payload: dict) -> None:
    path = _quoted_file(payload)
    if path is not None and str(payload.get("source") or "") in ("compact", "clear"):
        path.unlink(missing_ok=True)


def classify_prompt(prompt: str) -> list[str]:
    text = prompt.strip()
    low = re.sub(r"\s+", " ", text.lower())
    words = low.split()
    head = re.sub(r"^(?:(?:please|ok|okay|yes|yeah|so|and|then)[,.!]?\s+)+", "", low)
    classes = []
    if words and len(words) <= 8 and any(head == w or re.match(re.escape(w) + r"(?:[,.!:]|\s)", head)
                                         for w in CONTINUE_WORDS):
        classes.append("continue")
    if DONE_RE.match(text):
        classes.append("done")
    if REGRESSION_RE.search(text):
        classes.append("regression")
    if STATUS_RE.search(text):
        classes.append("status")
    return classes



def user_prompt(root: Path, payload: dict, config: dict) -> int:
    prompt = owner_words(str(payload.get("prompt") or ""))
    if not prompt:
        return 0
    words = len(prompt.split())
    classes = classify_prompt(prompt)
    rule_like = bool(RULE_RE.search(prompt))
    append_metric(root, "prompt", hash=sha256_text(prompt)[:16], words=words, classes=classes, rule_like=rule_like)
    state = load_state(root)
    passed, total = features_counts(root)
    vocab = matching_vocabulary(root, prompt)
    lines = [f"errorlimit: phase={state.get('phase')} size={state.get('size') or 'n/a'} "
             f"brief={state.get('brief_id') or 'none'} features={passed}/{total}."]
    noted = set(classes)
    if "regression" in noted and not REGRESSION_RE.search(RETRY_RE.sub(" ", prompt)):
        noted.discard("regression")
    if words > STATUS_NOTE_MAX_WORDS:
        noted.discard("status")
    lines += [note for cls, note in NOTES if cls in noted] + ([RULE_NOTE] if rule_like else [])
    lines += first_time(payload, [f'Vocabulary entry "{term}" applies (quoted from .claude/vocabulary.md):\n{body}'
                                  for term, body in vocab])
    if OWNER_TESTS_RE.search(prompt):
        lines += accept_owner_tests(root)
    started = time.monotonic()
    found = sources.note(root, prompt)
    if found:
        append_metric(root, "sources", ms=round((time.monotonic() - started) * 1000), chars=len(found[0]))
    from lib import stop_holds
    lines += found + rules_note(root, prompt, payload) + stop_holds.take(payload)
    log_event(root, "hook", event="user-prompt", words=words, classes=classes, vocabulary=[t for t, _ in vocab])
    return hook_context("\n".join(lines), "UserPromptSubmit")
