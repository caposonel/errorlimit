from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

from lib import bash_watch, core, curate, deslop, drafts, folder_sessions, handoff, integrity, stop_holds, web_pages
from lib.approved_commands import start_record
from lib.folder_sessions import work_fingerprint
from lib.commands import owner_observation_line
from lib.core import (append_ledger, append_metric, atomic_write, emit_json, features_counts, git, hook_block,
                      last_progress_entry, load_state, log_event, now_iso, open_findings, read_text,
                      save_state, sha256_file, sha256_text, verification_summary)
from lib.bash_rules import is_artifact
from lib.bash_self import SCRIPT
from lib.hooks_guard import tracked_files_count
from lib.housekeeping import prune_records
from lib.retire import RETIRED
from lib.hooks_prompt import forget_quoted, phase_lines

ASSERTION_WORDS = ("successfully", "all tests pass", "tests pass", "all passing", "fully working", "works perfectly",
                   "verified", "no errors", "production-ready", "bug-free", "everything passes", "100%")
NEXT_STEP = {"idle": "edit, then stop (verified at stop)", "brief": "finish /errorlimit:brief",
             "plan": "errorlimit plan approve", "build": "errorlimit verify", "verify": "fix, then errorlimit verify",
             "accept": "owner: errorlimit accept"}
NO_TESTS_YET = "this project has no tests yet"
UNVERIFIED = f"errorlimit: nothing was verified: {NO_TESTS_YET}. /errorlimit:brief adds examples and tests."


def reset_session_counters(state: dict) -> None:
    counters = state.setdefault("counters", {})
    counters["repeats"] = {}
    counters["stop_blocks"] = 0
    state["session_written_files"] = []


def next_step(state: dict) -> str:
    return NEXT_STEP.get(str(state.get("phase")), "errorlimit status")



def ledger_conflict(last: dict | None, passed: int, total: int) -> str | None:
    if not last:
        return None
    recorded = str(last.get("features") or "")
    if not re.match(r"^\d+/\d+$", recorded) or recorded == f"{passed}/{total}":
        return None
    return (f"STATE CONFLICT: PROGRESS.md says features {recorded} but features.json says {passed}/{total}. "
            "Run `errorlimit status` before anything else and report the conflict to the owner.")


def session_start(root: Path, payload: dict, config: dict) -> int:
    source = str(payload.get("source") or "startup")
    forget_quoted(payload)
    nested = bool(os.environ.get(integrity.NESTED_ENV))
    owner_started = source in ("startup", "resume") and not nested
    outside = integrity.baseline(root) if owner_started else []
    state = load_state(root)
    if not nested:
        if source in ("startup", "clear"):
            reset_session_counters(state)
            state["counters"]["session_start_fp"] = work_fingerprint(root)
            folder_sessions.begin(root, state, payload.get("session_id"))
        state["counters"]["tracked_files_at_start"] = tracked_files_count(root)
        start_record(root, state)
        save_state(root, state)
        left = prune_records(root)
        if left:
            log_event(root, "housekeeping", problems=left[:5])
    passed, total = features_counts(root)
    last = last_progress_entry(root)
    conflict = ledger_conflict(last, passed, total)
    status = git(root, "status", "--short")
    status_lines = [l.strip() for l in status.stdout.splitlines()[:10]] if status.returncode == 0 else []
    lines = [conflict] if conflict else []
    findings, recheck = open_findings(root)
    lines += [
        f"errorlimit session card ({source}).",
        f"Phase: {state.get('phase')} | size: {state.get('size') or 'n/a'} | brief: {state.get('brief_id') or 'none'}"
        f" | plan critiqued: {'yes' if state.get('plan_critiqued') else 'no'}",
        f"Features passed: {passed}/{total} | open findings: {findings}"
        + (f" ({recheck} to re-check at the next stop)" if recheck else "") + " | last verification: "
        f"{verification_summary(state)}",
        "Last ledger entry: " + (last["raw"] if last else "none yet (run `errorlimit status`)"),
        "git status --short (first 10 lines): " + ("; ".join(status_lines) if status_lines else
                                                   ("clean" if status.returncode == 0 else "unavailable")),
        *phase_lines(state.get("phase")),
        f"errorlimit's script: python3 \"{SCRIPT.as_posix()}\" <command>. Run errorlimit by this full path, as the "
        "skills do, not through a shell variable or another copy on disk.",
    ]
    if outside:
        lines.append(f"Protected files changed outside errorlimit since the last session, accepted now: "
                     f"{', '.join(outside)}. Tell the owner, in case they did not change them.")
    curation = None if nested else curate.start_line(curate.claude_home(), root)
    lines += [curation] if curation else []
    log_event(root, "hook", event="session-start", source=source, conflict=bool(conflict), outside=outside)
    return handoff.start_context(payload, "\n".join(lines))





def verified_recently(state: dict, fp: str | None = None) -> bool:
    last = state.get("last_verification")
    return isinstance(last, dict) and bool(last.get("ok")) and (fp is None or last.get("fingerprint") == fp)


def check_brief_hash(root: Path, state: dict) -> str | None:
    expected = state.get("brief_hash")
    if not expected:
        return None
    brief = root / "BRIEF.md"
    if not brief.exists():
        return ("BRIEF.md is missing although a brief was approved (rule: the brief is the owner's words); "
                "restore it with `git checkout -- BRIEF.md` and tell the owner.")
    if sha256_text(read_text(brief)) != expected:
        return ("brief modified after approval (rule: the brief is the owner's words, never the agent's); restore "
                "BRIEF.md with `git checkout -- BRIEF.md` and tell the owner what you wanted to change.")
    return None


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


def unexplained_tests(root: Path) -> list[str]:
    if not (root / "tests").is_dir() or git(root, "rev-parse", "--verify", "HEAD").returncode != 0:
        return []
    changed = git(root, "diff", "--name-only", "-z", "HEAD", "--", "tests").stdout.split("\0")
    changed += git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", "tests").stdout.split("\0")
    promoted = promoted_test_hashes(root)
    return [rel for rel in dict.fromkeys(changed) if rel and not is_artifact(rel)
            and not (rel in promoted and (not promoted[rel] or promoted[rel] == (sha256_file(root / rel) or RETIRED)))]


def check_tests_changed(root: Path, state: dict) -> str | None:
    files = unexplained_tests(root)
    return (f"tests changed outside promote-tests: {', '.join(files[:5])} (rule: the builder never edits tests). Do "
            "not restore them unasked: ask the owner whether they changed them; their reply \"I changed the tests\" "
            "accepts these files as they are now. If not, restore them with `git checkout -- tests/<file>`, delete "
            "stray untracked files with `rm tests/<file>`, and stage new tests in .errorlimit/tests_staging/ for "
            "`errorlimit promote-tests`.") if files else None


def check_protected(root: Path, state: dict) -> str | None:
    return (check_brief_hash(root, state) or check_tests_changed(root, state)
            or integrity.reason(integrity.findings(root)) or integrity.hooks_off(root))


def run_verify_module(root: Path) -> dict | None:
    try:
        from lib import verify
        run = verify.run_verify
    except Exception as exc:
        log_event(root, "stop", step="verify", status="module missing", error=f"{type(exc).__name__}: {exc}")
        return None
    try:
        result = run(root)
    except Exception as exc:
        return {"ok": False, "summary": f"verify crashed: {type(exc).__name__}: {exc}", "counts": {}, "failures": [],
                "record_path": None}
    if isinstance(result, dict):
        return result
    return {"ok": bool(result), "summary": str(result), "counts": {}, "failures": [], "record_path": None}


def maybe_verify(root: Path, state: dict, fp: str) -> tuple[dict | None, str | None]:
    phase = state.get("phase")
    if phase in ("brief", "plan") or (phase not in ("build", "verify") and verified_recently(state, fp)):
        return None, None
    result = run_verify_module(root)
    if result is None:
        return {"ok": None, "summary": "verification module missing", "counts": {}, "failures": [],
                "record_path": None, "missing": True}, None
    fresh = load_state(root)
    fresh["last_verification"] = {"ok": bool(result.get("ok")), "summary": str(result.get("summary") or ""),
                                  "at": now_iso(), "fingerprint": fp, "record_path": result.get("record_path"),
                                  "counts": result.get("counts") or {}}
    save_state(root, fresh)
    if result.get("ok") or result.get("no_tests_yet"):
        return result, None
    names = ", ".join(str(f.get("name") or f.get("id") or f) if isinstance(f, dict) else str(f)
                      for f in (result.get("failures") or [])[:5])
    reason = f"verification failed: {result.get('summary') or 'see the record'}."
    if names:
        reason += f" Failing: {names}."
    if result.get("counts"):
        reason += f" Counts: {json.dumps(result.get('counts'), sort_keys=True)}."
    counts = result.get("counts") or {}
    code = any(c.get("failed") or c.get("errors") or ("collected" not in c and c.get("ok") is False)
               for c in (counts, *(counts.get(k) or {} for k in ("visible", "hidden", "typecheck", "lint"))))
    reason += (" Fix the code, not the tests, then stop again" if code else " No test failed on the code, so code "
               "changes will not clear this: deal with the cause named above, then stop again")
    return result, reason + f"; details in {result.get('record_path') or '.errorlimit/last_verification.md'}."


def open_promoted(run_dir: Path) -> list[dict]:
    data = core.read_json(Path(run_dir) / "findings.json", [])
    items = data.get("findings", []) if isinstance(data, dict) else data if isinstance(data, list) else []
    return [f for f in items if isinstance(f, dict) and f.get("promoted")
            and str(f.get("status", "open")).lower() == "open"]


def write_last_verification(root: Path, state: dict, verify_result: dict | None, fp: str, decision: str) -> None:
    passed, total = features_counts(root)
    last = state.get("last_verification") if isinstance(state.get("last_verification"), dict) else {}
    lines = ["# Last verification", "",
             "Generated by errorlimit at every Stop; the only allowed source for completion summaries.", "",
             f"- at: {now_iso()}",
             f"- phase: {state.get('phase')} | size: {state.get('size') or 'n/a'} | brief: {state.get('brief_id') or 'none'}",
             f"- features passed: {passed}/{total}"]
    if verify_result is None:
        if last.get("ok") and last.get("fingerprint") == fp:
            lines.append(f"- result: PASS (work unchanged since {last.get('at')}; {last.get('summary')})")
        else:
            previous = f"; previous: {last.get('summary')} at {last.get('at')}" if last else ""
            lines.append(f"- result: UNVERIFIED (no verification ran in this stop; phase {state.get('phase')}{previous})")
    elif verify_result.get("missing"):
        lines.append("- result: UNVERIFIED (verification module missing)")
    else:
        lines.append("- result: " + ("PASS" if verify_result.get("ok") else f"UNVERIFIED ({NO_TESTS_YET})"
                                     if verify_result.get("no_tests_yet") else "FAIL"))
        lines.append(f"- summary: {verify_result.get('summary') or '-'}")
        if verify_result.get("counts"):
            lines.append(f"- counts: {json.dumps(verify_result.get('counts'), sort_keys=True)}")
        failures = verify_result.get("failures") or []
        if failures:
            lines.append("- failures:")
            lines += [f"  - {f.get('name') or f.get('id') or f}" if isinstance(f, dict) else f"  - {f}"
                      for f in failures[:10]]
        if verify_result.get("record_path"):
            lines.append(f"- record: {verify_result['record_path']}")
    lines.append(owner_observation_line(state))
    lines.append(f"- stop decision: {decision}")
    atomic_write(root / core.STATE_DIR / core.LAST_VERIFICATION_FILE, "\n".join(lines) + "\n")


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


def flag_assertions(root: Path, payload: dict, verified_ok: bool) -> list[str]:
    low = last_assistant_text(payload).lower()
    found = [w for w in ASSERTION_WORDS if re.search(r"(?<![a-z])" + re.escape(w) + r"(?![a-z])", low)]
    if found and not verified_ok:
        log_event(root, "assertion_flag", words=found, verified=False)
        append_metric(root, "assertion_flag", words=found)
    return found


def stop(root: Path, payload: dict, config: dict) -> int:
    if os.environ.get(integrity.NESTED_ENV):
        log_event(root, "hook", event="stop", decision="allow", rule="nested")
        return 0
    session_id = payload.get("session_id")
    state = load_state(root)
    if payload.get("stop_hook_active") and not config.get("stop_reverify_when_active"):
        late = handoff.stop_reason(root, payload)
        if late and stop_holds.holds(config, "handoff"):
            log_event(root, "hook", event="stop", decision="block", rule="handoff")
            return hook_block(late)
        state["counters"]["stop_blocks"] = 0
        owed = UNVERIFIED if state["counters"].pop("unverified_owed", False) else ""
        save_state(root, state)
        append_ledger(root, state.get("phase"), "stop allowed (stop_hook_active: continuing after a block)",
                      session_id=session_id, next=next_step(state))
        flag_assertions(root, payload, verified_recently(state))
        log_event(root, "hook", event="stop", decision="allow", rule="stop_hook_active")
        owed = f"{owed} {stop_holds.keep(payload, [('handoff', late)] if late else [])}".strip()
        return web_pages.shown(web_pages.guarded(root, payload, last_assistant_text(payload))[1], owed)
    fp = work_fingerprint(root)
    changed, theirs, own = folder_sessions.since_start(root, state, session_id)
    unchanged = fp == state["counters"].get("session_start_fp") if changed is None else not changed
    settled = bool(changed) and not own
    reason = check_protected(root, state) or bash_watch.unresolved(root, state)
    rule = "integrity" if reason else ""
    verify_result = again = old = None
    if reason is None and not (unchanged or settled):
        key = folder_sessions.own_key(root, None if changed is None else own, fp)
        again = folder_sessions.told(state, session_id, key)
    docs = [] if reason or changed is None or unchanged or settled or again else folder_sessions.documents_only(
        root, own, [*(config.get("test_paths") or ["tests"]), *(config.get("hidden_test_paths") or [])])
    if reason is None and not (unchanged or settled or again or docs):
        verify_result, reason = maybe_verify(root, state, fp)
        state = load_state(root)
        rule = "verify" if reason else rule
        mine = set(own) | (set(changed or ()) - set(theirs))
        old = folder_sessions.inherited(state, session_id, verify_result, mine) if reason else None
        reason = folder_sessions.tell(state, session_id, key, verify_result, reason, old)
        rule = rule if reason else ""
    verified_ok = bool(verify_result and verify_result.get("ok")) or (verify_result is None and verified_recently(state, fp))
    if reason and rule == "verify" and theirs:
        reason = folder_sessions.note(theirs) + reason
    pages, web = web_pages.guarded(root, payload, last_assistant_text(payload))
    reported: list[tuple[str, str]] = []

    def page_or_draft() -> tuple[str, str | None]:
        draft = drafts.guarded(root, "stop", drafts.at_stop, root, payload, last_assistant_text(payload))
        return "pages" if pages else "draft", " ".join(r for r in (pages, draft) if r) or None

    if reason is None:
        held, reason, reported = stop_holds.sift(config, payload, (
            lambda: ("deslop", deslop.guarded(root, deslop.at_stop, payload) or (
                deslop.guarded(root, deslop.project_due, state) if verified_ok else None)),
            page_or_draft, lambda: ("handoff", handoff.stop_reason(root, payload))))
        rule = held or rule
    flagged = flag_assertions(root, payload, verified_ok)
    counters = state["counters"]
    cap = int(config.get("stop_block_cap") or 3)
    if reason:
        counters["stop_blocks"] = int(counters.get("stop_blocks") or 0) + 1
        if counters["stop_blocks"] > cap:
            counters["stop_blocks"] = 0
            save_state(root, state)
            write_last_verification(root, state, verify_result, fp, f"allowed, UNRESOLVED: {reason}")
            append_ledger(root, state.get("phase"), f"UNRESOLVED after {cap} blocks: {reason}", session_id=session_id,
                          next="owner decision needed")
            log_event(root, "hook", event="stop", decision="allow", rule="stop_block_cap", reason=reason[:300])
            return emit_json({"systemMessage": f"errorlimit: UNRESOLVED after {cap} blocked stops: {reason[:300]}"})
        counters["unverified_owed"] = bool(verify_result and verify_result.get("no_tests_yet"))
        save_state(root, state)
        write_last_verification(root, state, verify_result, fp, f"blocked ({rule}): {reason}")
        append_ledger(root, state.get("phase"), f"stop blocked ({rule}): {reason}", session_id=session_id,
                      next="fix, then stop again")
        log_event(root, "hook", event="stop", decision="block", rule=rule, reason=reason[:300],
                  blocks=counters["stop_blocks"])
        return hook_block(reason)
    counters["stop_blocks"] = 0
    counters.pop("unverified_owed", None)
    save_state(root, state)
    unresolved = (f"UNRESOLVED: the same failure as at {again['at']}, and nothing this session changed has changed "
                  f"since, so verification was not run again. {again['summary']}") if again else ""
    only_docs = f"only documents changed ({', '.join(docs[:5])}), so the tests were not run" if docs else ""
    write_last_verification(root, state, verify_result, fp,
                            "allowed" + (f", {unresolved}" if again else "") + (f", {only_docs}" if docs else ""))
    missing = bool(verify_result and verify_result.get("missing"))
    note = "stop allowed" + ("; verification module missing" if missing else "") + (f"; {unresolved}" if again else "")
    note += "; nothing changed in this session, so nothing was verified" if unchanged else ""
    note += ("; verification failed, but every failure was already failing before this session changed anything and "
             f"names no file it changed, so it was sent back once only: {verify_result.get('summary')}"
             ) if old == "told" and verify_result else ""
    note += ("; nothing this session changed is unchecked, so nothing was verified"
             + (f"; changed by another session: {', '.join(theirs[:5])}" if theirs else "")) if settled else ""
    no_tests = bool(verify_result and verify_result.get("no_tests_yet"))
    note += f"; {NO_TESTS_YET}, so nothing was verified" if no_tests else ""
    note += f"; {only_docs}" if docs else ""
    if flagged and not verified_ok:
        note += "; assertion vocabulary without verification: " + ", ".join(flagged)
    untested = [str(x) for x in (verify_result or {}).get("untested") or []]
    note += "".join(f"; not checked: {x}" for x in untested)
    new_untested = bool(untested) and state.get("untested_told") != untested
    if verify_result and not missing and state.get("untested_told", []) != untested:
        state["untested_told"] = untested
        save_state(root, state)
    append_ledger(root, state.get("phase"), note, session_id=session_id, next=next_step(state))
    log_event(root, "hook", event="stop", decision="allow", rule="", flagged=flagged)
    if missing:
        return web_pages.shown(web, "errorlimit: verification module missing; nothing was verified.")
    from lib import commits, readers
    opinion = drafts.guarded(root, "stop readers", readers.under_answer, root, payload, last_assistant_text(payload))
    unverified = UNVERIFIED if no_tests else ""
    shown = again and not again.get("inherited")
    later = "errorlimit: not checked, and not counted as a failure: " + "; ".join(untested) if new_untested else ""
    commit = None if again or old else deslop.guarded(root, commits.at_stop, payload)
    if commit and not stop_holds.holds(config, "commit"):
        reported, commit = [*reported, ("commit", commit)], None
    for name, text in reported:
        log_event(root, "hook", event="stop", decision="report", rule=name, reason=text[:300])
    said = " ".join(m for m in (web, f"errorlimit: {unresolved}" if shown else "", unverified, later,
                                f"errorlimit: {only_docs}." if docs else "", opinion,
                                stop_holds.keep(payload, reported)) if m)
    return commits.send(commit, said)


def session_end(root: Path, payload: dict, config: dict) -> int:
    if os.environ.get(integrity.NESTED_ENV):
        return 0
    t0 = time.monotonic()
    session_id = str(payload.get("session_id") or "unknown")
    handoff.at_end(payload)
    state = load_state(root)
    append_ledger(root, state.get("phase"), f"session end ({payload.get('reason') or 'unknown'})",
                  session_id=session_id, next=next_step(state))
    reset_session_counters(state)
    save_state(root, state)
    log_event(root, "hook", event="session-end", session_id=session_id,
              elapsed_ms=int((time.monotonic() - t0) * 1000))
    return 0


def subagent_stop(root: Path, payload: dict, config: dict) -> int:
    agent = str(payload.get("agent_type") or payload.get("agent_name") or "")
    if agent.split(":")[-1] != "test-writer":
        return 0
    staging = root / core.STATE_DIR / "tests_staging"
    files = [p for p in staging.rglob("*") if p.is_file()] if staging.is_dir() else []
    if not files:
        log_event(root, "hook", event="subagent-stop", agent=agent, promoted=0, reason="staging empty")
        return 0
    cmd = [sys.executable, str(core.PLUGIN_ROOT / "scripts" / "errorlimit.py"), "--project", str(root),
           "promote-tests", "--from", str(staging)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        log_event(root, "hook", event="subagent-stop", agent=agent, staged=len(files), promote_exit=proc.returncode,
                  stderr=proc.stderr[-300:])
    except (OSError, subprocess.TimeoutExpired) as exc:
        log_event(root, "hook", event="subagent-stop", agent=agent, error=str(exc)[:300])
    return 0
