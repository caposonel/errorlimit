from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from lib.core import (SIZES, TEMPLATES_DIR, CliError, append_ledger, append_metric,
                      atomic_write, load_config, load_features, load_state, log_event, now_iso, output, read_text,
                      require_initialized, resolve_root, save_features, set_phase, sha256_text)
from lib.retire import brief_retire, replace_examples, replaced_examples, retire_unbuilt

SECTIONS = ["User said", "Vocabulary applied", "Goal", "Appetite", "Interpretation chosen",
            "Interpretations rejected", "Acceptance examples", "Will NOT do", "Must not change", "Boundaries",
            "Assumptions", "Open questions", "Risk flags", "Verification plan", "Provenance"]
INSTRUCTION_SECTIONS = ("Goal", "Appetite", "Boundaries", "Will NOT do", "Must not change", "Verification plan")
QUALIFIERS = ("only", "never", "always", "except", "must", "at most", "at least", "without")
TAG_RE = re.compile(r"(user-said|vault:\S+|explored:\S+|translator default)")
MAX_LINES, MAX_CHARS, MAX_INSTRUCTIONS = 120, 8000, 15
DRAFT_REL = Path(".errorlimit") / "drafts" / "BRIEF.draft.md"
ORDER = SECTIONS[:7] + ["Replaces"] + SECTIONS[7:]
_CANON = {s.lower(): s for s in ORDER}

FALLBACK_TEMPLATE = """---
status: draft
brief_id:
size: feature
created:
approved_at:
hash:
---
# Brief

## User said

## Vocabulary applied
- none

## Goal
- <one sentence: the outcome in the owner's words>

## Appetite
- <how much change is acceptable: files, hours, scope>

## Interpretation chosen
- <the reading the owner picked, as a one-sentence story>

## Interpretations rejected
- <the other readings, each with why it was rejected>

## Acceptance examples
### A1
- given: <context>
- when: <action>
- then: <observable outcome>
- negative: no
- approved: pending

### A2
- given: <context>
- when: <wrong or edge input>
- then: <refusal or error the owner expects>
- negative: yes
- approved: pending

## Will NOT do
- <explicit exclusions>

## Must not change
- <files, behaviour or data that stay as they are>

## Boundaries
- Always: <what the agent does without asking>
- Ask first: <what needs the owner>
- Never: <what is forbidden> -> hook

## Assumptions
Known failures of previous attempts: none
1. <assumption> (translator default)

## Open questions
- none (default: <what the planner should assume>)

## Risk flags
- none

## Verification plan
- <which tests and checks prove the acceptance examples>

## Provenance
- translator: /errorlimit:brief; owner words verbatim under User said; additions marked [added]
"""



def split_frontmatter(text: str) -> tuple[dict, str]:
    m = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n?(.*)$", text, re.S)
    if not m:
        return {}, text
    fm: dict[str, str] = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep:
            fm[key.strip()] = value.strip().strip("\"'")
    return fm, m.group(2)


def render_frontmatter(fm: dict) -> str:
    return "---\n" + "".join(f"{k}: {v if v not in (None, '') else ''}\n".rstrip() + "\n" for k, v in fm.items()) + "---\n"


def parse_sections(body: str) -> tuple[str, list[dict]]:
    preamble: list[str] = []
    sections: list[dict] = []
    current: dict | None = None
    for line in body.splitlines():
        m = re.match(r"^(#{1,6})\s+(.+?)\s*:?\s*$", line)
        if m and m.group(2).strip().lower() in _CANON or (m and m.group(1) == "##"):
            current = {"heading": line.rstrip(), "canonical": _CANON.get(m.group(2).strip().lower()), "lines": []}
            sections.append(current)
        elif current is None:
            preamble.append(line)
        else:
            current["lines"].append(line)
    for s in sections:
        s["body"] = "\n".join(s.pop("lines")).strip("\n")
    return "\n".join(preamble), sections


def render_sections(preamble: str, sections: list[dict]) -> str:
    out = preamble.rstrip("\n") + "\n\n" if preamble.strip() else ""
    for s in sections:
        out += s["heading"] + "\n" + (s["body"].rstrip("\n") + "\n" if s["body"].strip() else "") + "\n"
    return out


def set_section(body: str, name: str, content: str) -> str:
    preamble, sections = parse_sections(body)
    for s in sections:
        if s["canonical"] == name:
            s["body"] = content
            return render_sections(preamble, sections)
    sections.append({"heading": f"## {name}", "canonical": name, "body": content})
    return render_sections(preamble, sections)


def list_items(body: str) -> list[str]:
    items: list[str] = []
    current: str | None = None
    for line in body.splitlines():
        if re.match(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+", line):
            if current is not None:
                items.append(current)
            current = re.sub(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+", "", line).rstrip()
        elif current is not None and line.strip():
            current += " " + line.strip()
    if current is not None:
        items.append(current)
    return items


def strip_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->[ \t]*\n?", "", text, flags=re.S)


def parse_example(item: str) -> dict:
    low = item.lower()
    approved = re.search(r"approved\s*:\s*(yes|no|skip|pending|shown)", low)
    negative = re.search(r"negative\s*:\s*(yes|no|true|false)", low)
    g = re.search(r"given\s+(.*?)[,;]?\s+when\s+(.*?)[,;]?\s+then\s+(.*)", item, re.I | re.S)
    strip = lambda s: re.sub(r"(?i)[.;,]?\s*(negative|approved)\s*:\s*\w+", "", s).strip(" .")  # noqa: E731
    ident = re.match(r"^([A-Za-z]+\d+)\s*[:.)-]", item)
    return {"id": ident.group(1) if ident else "", "text": item,
            "given": strip(g.group(1)) if g else "", "when": strip(g.group(2)) if g else "",
            "then": strip(g.group(3)) if g else strip(re.sub(r"^[A-Za-z]+\d+\s*[:.)-]\s*", "", item)),
            "negative": bool(negative and negative.group(1) in ("yes", "true")) or "[negative]" in low,
            "approved": approved.group(1) if approved else None}


def parse_examples(body: str) -> list[dict]:
    blocks = re.split(r"^###\s+(\S+)\s*$", body, flags=re.M)
    if len(blocks) < 3:
        return [parse_example(i) for i in list_items(body)]
    out = []
    for ident, text in zip(blocks[1::2], blocks[2::2]):
        fields: dict[str, str] = {}
        for line in text.splitlines():
            m = re.match(r"^\s*[-*]?\s*(given|when|then|negative|approved)\s*:\s*(.*)$", line, re.I)
            if m:
                fields[m.group(1).lower()] = m.group(2).strip()
        approved = fields.get("approved", "").lower()
        out.append({"id": ident, "text": " ".join(text.split()), "given": fields.get("given", ""),
                    "when": fields.get("when", ""), "then": fields.get("then", ""),
                    "negative": fields.get("negative", "").lower() in ("yes", "true"),
                    "approved": approved if approved in ("yes", "no", "skip", "pending", "shown") else None})
    return out


def parse_replaces(body: str) -> list[dict]:
    out = []
    for item in list_items(body):
        m = re.match(r"^(F\d+-A\d+)\s*:\s*approved\s*:\s*(yes|no|pending|shown)\b", item.strip(), re.I)
        if item.strip().lower().rstrip(".") != "none":
            out.append({"id": m.group(1).upper() if m else "", "approved": m.group(2).lower() if m else None, "text": item})
    return out



def validate_brief_text(text: str, expect_status: str = "draft", final: bool = False) -> tuple[list[str], list[str], dict]:
    problems: list[str] = []
    warnings: list[str] = []
    fm, body = split_frontmatter(text)
    body = strip_comments(body)
    if not fm:
        problems.append("frontmatter missing (--- status / brief_id / size ---)")
    else:
        if fm.get("status") != expect_status:
            problems.append(f"frontmatter status is {fm.get('status')!r}, expected {expect_status!r}")
        if not fm.get("brief_id"):
            problems.append("frontmatter brief_id missing")
        if fm.get("size") not in SIZES:
            problems.append("frontmatter size must be one of " + ", ".join(SIZES))
    _, sections = parse_sections(body)
    present = [s["canonical"] for s in sections if s["canonical"]]
    missing = [s for s in SECTIONS if s not in present]
    if missing:
        problems.append("missing sections: " + ", ".join(missing))
    if len(set(present)) != len(present):
        problems.append("duplicate sections")
    if present != [s for s in ORDER if s in present]:
        problems.append("sections out of order; required order: " + ", ".join(SECTIONS))
    non_blank = [l for l in body.splitlines() if l.strip()]
    if len(non_blank) > MAX_LINES or len(body) > MAX_CHARS:
        problems.append(f"brief exceeds one page ({len(non_blank)} lines, {len(body)} chars; cap {MAX_LINES} lines "
                        f"or {MAX_CHARS} chars)")
    by = {s["canonical"]: s["body"] for s in sections if s["canonical"]}
    instructions = sum(len(list_items(by.get(n, ""))) for n in INSTRUCTION_SECTIONS)
    if instructions > MAX_INSTRUCTIONS:
        problems.append(f"{instructions} instruction items across {', '.join(INSTRUCTION_SECTIONS)}; cap is "
                        f"{MAX_INSTRUCTIONS}")
    user_said = by.get("User said", "").strip()
    if not user_said:
        problems.append("User said is empty; it must hold the owner's words verbatim")
    examples = parse_examples(by.get("Acceptance examples", ""))
    if not 2 <= len(examples) <= 3:
        problems.append(f"{len(examples)} acceptance examples; need two or three")
    if examples and not any(e["negative"] for e in examples):
        problems.append("no negative acceptance example (tag one with `negative: yes`)")
    for i, e in enumerate(examples, 1):
        if e["approved"] is None:
            problems.append(f"acceptance example {e['id'] or i} lacks `approved: pending|shown|yes|no|skip`")
        elif e["approved"] == "pending":
            (problems if final else warnings).append(
                f"acceptance example {e['id'] or i} is still `approved: pending`; write `shown` once the owner has "
                "seen the list, or the owner's own yes or no, before `brief finalize`")
        if not (e["then"] or e["text"].strip()):
            problems.append(f"acceptance example {e['id'] or i} has no `then` outcome")
    replaces = parse_replaces(by.get("Replaces", ""))
    for r in replaces:
        if not r["id"]:
            problems.append(f"Replaces line not understood: {r['text']!r}; write `- F4-A1: approved: pending`")
        elif r["approved"] not in ("yes", "shown"):
            (problems if final else warnings).append(
                f"replacing {r['id']} is `approved: {r['approved']}`; before `brief finalize` write `shown` once the "
                "owner has seen the line, or the owner's own yes; after the owner's no, that line and whatever "
                "contradicts the example leave the brief")
    assumptions = list_items(by.get("Assumptions", ""))
    untagged = [a for a in assumptions if not TAG_RE.search(a)]
    if untagged:
        problems.append(f"{len(untagged)} assumption(s) without a tag (user-said, vault:<path>, explored:<file>, "
                        "translator default)")
    rest = "\n".join(b for n, b in by.items() if n != "User said").lower()
    dropped = [q for q in QUALIFIERS if re.search(r"\b" + re.escape(q) + r"\b", user_said.lower())
               and not re.search(r"\b" + re.escape(q) + r"\b", rest)]
    if dropped:
        problems.append("qualifiers from User said missing in the brief body: " + ", ".join(dropped))
    placeholders = sorted(set(re.findall(r"<[^<>\n]{1,60}>", body)))
    if placeholders:
        problems.append("unfilled placeholders: " + ", ".join(placeholders[:5]))
    if "TODO" in body:
        warnings.append("TODO left in the brief")
    never = [i for i in list_items(by.get("Boundaries", "")) if i.lower().startswith("never")]
    if any("-> hook" not in i for i in never):
        warnings.append("a Never boundary is not flagged `-> hook`; only hooked rules are enforced")
    return problems, warnings, {"examples": examples, "user_said": user_said,
                                "instructions": instructions, "goal": by.get("Goal", ""),
                                "replaces": list(dict.fromkeys(r["id"] for r in replaces if r["id"])),
                                "replaces_asked": all(r["approved"] == "yes" for r in replaces)}



def load_template(root: Path) -> str:
    for candidate in (root / ".errorlimit" / "templates" / "BRIEF.template.md", TEMPLATES_DIR / "BRIEF.template.md"):
        text = read_text(candidate)
        if text.strip():
            return text
    return FALLBACK_TEMPLATE


def cmd_brief(args: Any) -> int:
    root = resolve_root(args)
    require_initialized(root)
    return {"begin": brief_begin, "draft": brief_draft, "finalize": brief_finalize, "check": brief_check,
            "retire": brief_retire}[args.action](root, args)


def _owner_words(args: Any) -> str:
    if getattr(args, "user_said_file", None):
        user_said = read_text(Path(args.user_said_file))
    else:
        user_said = str(getattr(args, "user_said", "") or "")
    if not user_said.strip():
        raise CliError("--user-said-file FILE (or --user-said TEXT) is required: the owner's words, verbatim")
    return user_said.strip()


def brief_revise(root: Path, args: Any, state: dict) -> int:
    phase = state.get("phase")
    if phase not in ("brief", "plan"):
        raise CliError(f"phase is {phase!r}; --revise changes a brief that is being written (phase brief) or is "
                       "approved and not yet built (phase plan)")
    added = _owner_words(args)
    draft_path = root / DRAFT_REL
    text = read_text(draft_path if phase == "brief" else root / "BRIEF.md")
    if not text.strip():
        raise CliError("no brief text to revise; run `errorlimit brief begin` without --revise")
    fm, body = split_frontmatter(text)
    said = next((s["body"] for s in parse_sections(body)[1] if s["canonical"] == "User said"), "")
    body = set_section(body, "User said", (said.rstrip() + "\n" if said.strip() else "") + "Owner added: " + added)
    brief_id = fm.get("brief_id") or state.get("brief_id")
    if phase == "plan":
        brief_id = "B-" + now_iso().replace("-", "").replace(":", "")[:15]
        fm.update({"status": "draft", "brief_id": brief_id, "created": now_iso(), "approved_at": "", "hash": ""})
        set_phase(root, state, "brief", "brief begin --revise", brief_id=brief_id, brief_hash=None,
                  plan_critiqued=False, allowlist=[])
        log_event(root, "brief", action="begin", brief_id=brief_id, size=fm.get("size"), revised=True)
    atomic_write(draft_path, render_frontmatter(fm) + body)
    append_metric(root, "brief_revise", brief_id=brief_id, phase=phase, words=len(added.split()))
    output(args, {"ok": True, "brief_id": brief_id, "draft": str(draft_path), "revised_from": phase},
           f"brief {brief_id}: the owner's new words are added to `User said`; draft: {draft_path}\n"
           "Next: change only what the new words change, then run `errorlimit brief draft`.")
    return 0


def brief_begin(root: Path, args: Any) -> int:
    state = load_state(root)
    if getattr(args, "revise", False):
        return brief_revise(root, args, state)
    if state.get("phase") != "idle":
        raise CliError(f"a task is already open here (brief {state.get('brief_id')}, phase {state.get('phase')}). "
                       "A different task: start it in a new worktree session, which gets its own errorlimit state "
                       "The same task with a changed brief: `errorlimit brief begin --revise "
                       "--user-said-file FILE` with the owner's new words (before the build), which keeps the brief.")
    user_said = _owner_words(args)
    config = load_config(root)
    size = getattr(args, "size", None) or "feature"
    brief_id = "B-" + now_iso().replace("-", "").replace(":", "")[:15]
    fm, body = split_frontmatter(load_template(root))
    fm.update({"status": "draft", "brief_id": brief_id, "size": size, "created": now_iso(),
               "approved_at": "", "hash": ""})
    body = set_section(body, "User said", user_said)
    invariants = [str(i).strip() for i in (config.get("invariants") or []) if str(i).strip()]
    if invariants:
        body = set_section(body, "Must not change", "\n".join(
            f"- {inv} (project invariant from .errorlimit/config.json)" for inv in invariants[:10]))
    draft = render_frontmatter(fm) + body
    draft_path = root / DRAFT_REL
    atomic_write(draft_path, draft)
    state["counters"].update({"edits_per_file": {}})
    set_phase(root, state, "brief", "brief begin", size=size, brief_id=brief_id, brief_hash=None,
              plan_critiqued=False, allowlist=[])
    append_metric(root, "brief_begin", brief_id=brief_id, size=size, words=len(user_said.split()))
    log_event(root, "brief", action="begin", brief_id=brief_id, size=size)
    output(args, {"ok": True, "brief_id": brief_id, "draft": str(draft_path), "size": size},
           f"brief {brief_id} begun ({size}); draft: {draft_path}\n"
           "Next: fill the draft, then run `errorlimit brief draft` to validate it.")
    return 0


def brief_draft(root: Path, args: Any) -> int:
    text = read_text(root / DRAFT_REL)
    if not text:
        raise CliError("no draft at .errorlimit/drafts/BRIEF.draft.md; run `errorlimit brief begin` first")
    problems, warnings, info = validate_brief_text(text)
    unknown, replaces = replaced_examples(root, info["replaces"])
    problems += unknown
    append_metric(root, "brief_draft", problems=len(problems), warnings=len(warnings))
    lines = ["draft OK" if not problems else "draft has problems:"] + [f"- {p}" for p in problems]
    if warnings:
        lines += ["warnings:"] + [f"- {w}" for w in warnings]
    output(args, {"ok": not problems, "problems": problems, "warnings": warnings, "replaces": replaces,
                  "examples": len(info["examples"]), "instructions": info["instructions"]}, "\n".join(lines + replaces))
    return 0 if not problems else 1


def brief_finalize(root: Path, args: Any) -> int:
    state = load_state(root)
    if state.get("phase") != "brief":
        raise CliError(f"phase is {state.get('phase')!r}; finalize runs in phase brief")
    text = read_text(root / DRAFT_REL)
    if not text:
        raise CliError("no draft; run `errorlimit brief begin` first")
    problems, _, info = validate_brief_text(text, final=True)
    problems += replaced_examples(root, info["replaces"])[0]
    if problems:
        raise CliError("draft invalid: " + "; ".join(problems) + ". Run `errorlimit brief draft` and fix it.")
    examples = info["examples"]
    if not any(e["approved"] in ("yes", "shown") for e in examples):
        raise CliError("no acceptance example is `approved: shown` or `approved: yes`; at least one must stand")
    fm, body = split_frontmatter(text)
    body = strip_comments(body)
    size = fm.get("size") or state.get("size") or "feature"
    skip_plan = bool(getattr(args, "skip_plan", False))
    if skip_plan and size == "project":
        raise CliError("--skip-plan is not allowed for project size: RESEARCH.md and a critiqued plan are required")
    fm.update({"status": "approved", "approved_at": now_iso(), "hash": sha256_text(body)})
    final = render_frontmatter(fm) + body
    brief_path = root / "BRIEF.md"
    old = read_text(brief_path)
    if old:
        old_fm, _ = split_frontmatter(old)
        atomic_write(root / ".errorlimit" / "drafts" / f"BRIEF.{old_fm.get('brief_id') or 'previous'}.superseded.md", old)
    atomic_write(brief_path, final)
    features = load_features(root)
    retired = retire_unbuilt(root, features, fm["brief_id"], "its brief was replaced before the build began")
    if info["replaces"]:
        replaced = replace_examples(root, features, fm["brief_id"], info["replaces"], info["user_said"][:600],
                                    info["replaces_asked"])
        retired = "; ".join(t for t in (retired, replaced) if t)
    gone = [r for r in features.get("retired") or [] if "feature" not in r]
    fid = f"F{len(features['features']) + len(gone) + 1}"
    kept = [e for e in examples if e["approved"] in ("yes", "skip", "shown")]
    goal_items = list_items(info["goal"]) or [l.strip() for l in info["goal"].splitlines() if l.strip()]
    features["features"].append({
        "id": fid, "title": (goal_items[0] if goal_items else fm["brief_id"])[:120], "brief_id": fm["brief_id"],
        "acceptance": [{"id": f"{fid}-A{i}", "given": e["given"], "when": e["when"], "then": e["then"] or e["text"],
                        "negative": e["negative"], "approved_by_user": e["approved"] == "yes"}
                       for i, e in enumerate(kept, 1)],
        "passes": False, "evidence": None, "verified_by": None, "verified_at": None})
    save_features(root, features)
    target = "build" if (skip_plan or size == "one-sentence") else "plan"
    set_phase(root, state, target, "brief finalize" + (" --skip-plan" if skip_plan else ""),
              brief_id=fm["brief_id"], brief_hash=sha256_text(final), size=size, plan_critiqued=False, allowlist=[])
    append_ledger(root, target, f"brief {fm['brief_id']} approved ({size}; {len(kept)} acceptance examples)"
                  + (f"; {retired}" if retired else ""),
                  next="errorlimit plan approve" if target == "plan" else "build, then errorlimit verify")
    append_metric(root, "brief_finalize", brief_id=fm["brief_id"], size=size, examples=len(examples),
                  approved=sum(e["approved"] == "yes" for e in examples),
                  shown=sum(e["approved"] == "shown" for e in examples),
                  skipped=sum(e["approved"] == "skip" for e in examples),
                  rejected=sum(e["approved"] == "no" for e in examples))
    output(args, {"ok": True, "brief_id": fm["brief_id"], "feature": fid, "phase": target, "hash": fm["hash"],
                  "retired": retired},
           f"BRIEF.md approved ({fm['brief_id']}); feature {fid} with {len(kept)} acceptance examples; phase -> {target}"
           + (f"\n{retired}" if retired else ""))
    return 0


def brief_check(root: Path, args: Any) -> int:
    state = load_state(root)
    expected = state.get("brief_hash")
    brief = root / "BRIEF.md"
    if not expected:
        output(args, {"ok": True, "status": "no approved brief"}, "no approved brief recorded in state")
        return 0
    if not brief.exists():
        output(args, {"ok": False, "status": "missing"}, "BRIEF.md is missing but state records an approved brief")
        return 1
    actual = sha256_text(read_text(brief))
    ok = actual == expected
    output(args, {"ok": ok, "expected": expected, "actual": actual},
           "BRIEF.md matches the approved hash" if ok else
           "BRIEF.md was modified after approval; restore it with `git checkout -- BRIEF.md`")
    return 0 if ok else 1
