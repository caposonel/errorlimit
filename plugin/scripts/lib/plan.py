from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from lib.brief import list_items
from lib.core import (CliError, append_ledger, append_metric, atomic_write, load_state, log_event, output,
                      read_text, require_initialized, resolve_root, save_state, set_phase)
from lib.integrity import owner_claude

PLAN_SECTIONS = ("Files", "Steps", "Test plan", "Assumptions")
CRITIQUE_INSTRUCTIONS = """# Plan critique packet

You are the plan critic. You see only the brief and the plan below; do not read the code or the
author's reasoning. Work by scenario walk-through, not by checklist (design report: scenario-based
reading beats checklists for requirements documents):

1. List every premise the plan rests on that could be wrong. For each, attach a checkable scenario:
   a concrete input or situation and the observable outcome that would show the premise false.
2. Walk each acceptance example of the brief through the plan step by step; note where the plan
   does not produce the stated outcome or silently changes the owner's words.
3. List what the plan leaves out that the brief's `Must not change`, `Boundaries` and
   `Verification plan` require.
4. End with `Verdict: proceed` or `Verdict: revise` and the three most important items.

Write Markdown with the headings `Premises at risk`, `Walk-through`, `Missing`, `Verdict`.
Never rewrite the plan; never add new scope; `find at least N problems` does not apply here.
"""


def plan_sections(text: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        m = re.match(r"^#{1,6}\s+(.+?)\s*:?\s*$", line)
        if m:
            name = m.group(1).strip()
            canon = next((s for s in PLAN_SECTIONS if s.lower() == name.lower()), name)
            current = canon
            sections.setdefault(current, "")
        elif current is not None:
            sections[current] += line + "\n"
    return sections


def parse_files(body: str) -> list[str]:
    out: list[str] = []
    for item in list_items(body):
        m = re.match(r"^`([^`]+)`", item.strip()) or re.match(r"^(\S+)", item.strip())
        if not m:
            continue
        path = m.group(1).strip().rstrip(":,;")
        if path and not path.lower().startswith(("none", "n/a")) and path not in out:
            out.append(path)
    return out


def run_headless(agent: str, prompt: str, root: Path) -> dict | None:
    try:
        from lib import review
        run = review.run_headless_agent
    except Exception:
        return None
    try:
        result = run(agent, prompt, root)
    except Exception as exc:
        return {"ok": False, "summary": f"headless agent crashed: {type(exc).__name__}: {exc}"}
    return result if isinstance(result, dict) else {"ok": bool(result), "output": str(result)}


def cmd_plan(args: Any) -> int:
    root = resolve_root(args)
    require_initialized(root)
    return {"critique": plan_critique, "approve": plan_approve}[args.action](root, args)


def plan_critique(root: Path, args: Any) -> int:
    state = load_state(root)
    if state.get("phase") != "plan":
        raise CliError(f"phase is {state.get('phase')!r}; the critique runs in phase plan")
    brief = read_text(root / "BRIEF.md")
    plan = read_text(root / "PLAN.md")
    if not brief:
        raise CliError("BRIEF.md missing; run /errorlimit:brief first")
    if not plan:
        raise CliError("PLAN.md missing; write it with sections ## Files, ## Steps, ## Test plan, ## Assumptions")
    brief_id = state.get("brief_id") or "unknown"
    packet_dir = root / ".errorlimit" / "review" / f"plan-{brief_id}"
    packet = packet_dir / "packet.md"
    atomic_write(packet, CRITIQUE_INSTRUCTIONS + "\n\n# BRIEF.md\n\n" + brief + "\n\n# PLAN.md\n\n" + plan)
    critique = packet_dir / "critique.md"
    prompt = f"Read {packet} and write the critique it asks for. Output only the critique Markdown."
    result = run_headless("plan-critic", prompt, root)
    text = str((result or {}).get("output") or (result or {}).get("text") or "") if result else ""
    if result and result.get("ok") and text.strip():
        atomic_write(critique, text)
        state["plan_critiqued"] = True
        save_state(root, state)
        message = f"critique written to {critique}"
        ok = True
    else:
        why = (result or {}).get("summary") or "review module or nested `claude -p` unavailable"
        terminal = "" if (result or {}).get("sign_in_refused") else (
            f" (for example `errorlimit plan critique` again after `{owner_claude('-p --agent plan-critic')}` "
            "in a second terminal writes it)")
        message = (f"headless critique unavailable ({why}). Spawn the `errorlimit:plan-critic` subagent on "
                   f"{packet}, save its output as {critique}{terminal}, then run `errorlimit plan approve`.")
        ok = False
    log_event(root, "plan", action="critique", brief_id=brief_id, headless=ok)
    append_metric(root, "plan_critique", brief_id=brief_id, headless=ok)
    output(args, {"ok": ok, "packet": str(packet), "critique": str(critique) if ok else None, "message": message},
           message)
    return 0


def plan_approve(root: Path, args: Any) -> int:
    state = load_state(root)
    if state.get("phase") != "plan":
        raise CliError(f"phase is {state.get('phase')!r}; approval runs in phase plan")
    plan_path = root / "PLAN.md"
    text = read_text(plan_path)
    if not text:
        raise CliError("PLAN.md missing")
    sections = plan_sections(text)
    missing = [s for s in PLAN_SECTIONS if s not in sections]
    if missing:
        raise CliError("PLAN.md lacks sections: " + ", ".join(f"## {s}" for s in missing))
    files = parse_files(sections["Files"])
    if not files:
        raise CliError("## Files lists no paths; the file list becomes the edit allowlist")
    prose = [f for f in files if re.search(r"[\s()<>|*?\"]", f) or not (re.search(r"[./\\]", f) or (root / f).exists())]
    if prose:
        raise CliError("## Files: each bullet starts with one path this plan creates or changes; these start with "
                       f"something else: {', '.join(repr(p) for p in prose)} (the file list becomes the edit "
                       "allowlist). Move notes to ## Assumptions.")
    brief_id = state.get("brief_id") or "unknown"
    critique = root / ".errorlimit" / "review" / f"plan-{brief_id}" / "critique.md"
    if state.get("size") == "project":
        if not critique.exists():
            raise CliError("project size requires a critique: run `errorlimit plan critique` first")
        if not (root / "RESEARCH.md").exists():
            raise CliError("project size requires RESEARCH.md (prior-art card) before leaving plan")
    atomic_write(root / "PLAN.approved.md", text)
    critiqued = bool(state.get("plan_critiqued")) or critique.exists()
    set_phase(root, state, "build", "plan approve", allowlist=files, plan_critiqued=critiqued)
    append_ledger(root, "build", f"plan approved for {brief_id}; allowlist of {len(files)} paths",
                  next="build, then errorlimit verify")
    append_metric(root, "plan_approve", brief_id=brief_id, files=len(files), critiqued=critiqued)
    output(args, {"ok": True, "allowlist": files, "critiqued": critiqued, "phase": "build"},
           f"PLAN.approved.md written; allowlist: {', '.join(files)}; phase -> build")
    return 0
