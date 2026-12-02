from __future__ import annotations

import datetime as _dt
import json
from pathlib import Path
from typing import Any

from lib.approved_commands import shape_problem, unapproved
from lib.bash_rules import is_artifact
from lib.brief import render_frontmatter, split_frontmatter
from lib.hooks_guard import outside_root
from lib.core import (DEFAULT_CONFIG, DEFAULT_STATE, FEATURES_FILE, FIXED, effective_config, LOG_FILE, PHASES, PROGRESS_FILE, SIZES, STATE_DIR, CliError,
                      append_ledger, append_metric, atomic_write, deep_merge, features_counts, git,
                      last_progress_entry, load_state, log_event, now_iso, open_findings, output, read_json, read_text,
                      require_initialized, resolve_root, save_state, set_phase, sha256_text, verification_summary, write_json)
from lib.report import load_jsonl
from lib.retire import retire_rejected, retired_in

SETTABLE = ("phase", "size", "brief_id", "brief_hash", "plan_critiqued", "allowlist", "last_review_commit",
            "session_written_files")


def _metric_records(root: Path) -> list[dict]:
    return load_jsonl(root / STATE_DIR / "metrics.jsonl")


def metrics_summary(root: Path, records: list[dict] | None = None) -> dict:
    counts: dict[str, int] = {}
    added = removed = 0
    last_drill = last_review = None
    for rec in _metric_records(root) if records is None else records:
        kind = str(rec.get("kind") or "?")
        counts[kind] = counts.get(kind, 0) + 1
        if kind == "edit":
            added += int(rec.get("added") or 0)
            removed += int(rec.get("removed") or 0)
        if kind == "drill":
            last_drill = rec.get("ts")
        if kind == "review":
            last_review = {k: rec.get(k) or [] for k in ("reviewers_run", "reviewers_failed", "reviewers_not_run")}
    return {"counts": counts, "lines_added": added, "lines_removed": removed, "last_drill": last_drill,
            "last_review": last_review}



PIPELINE_FILES = (PROGRESS_FILE, FEATURES_FILE)
EMPTY_TREE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
CARD_LIST_MAX = 5


def _shown(items: list[str], total: int | None = None) -> str:
    more = (len(items) if total is None else total) - CARD_LIST_MAX
    return ", ".join(items[:CARD_LIST_MAX]) + (f", and {more} more" if more > 0 else "")


def _project_file(rel: str) -> bool:
    if not rel or outside_root(rel):
        return False
    return rel not in PIPELINE_FILES and rel != STATE_DIR and not rel.startswith(STATE_DIR + "/")


def uncommitted_changes(root: Path) -> list[dict] | None:
    base = "HEAD" if git(root, "rev-parse", "--verify", "-q", "HEAD").returncode == 0 else EMPTY_TREE
    spec = ("--", ".", *(f":(exclude){p}" for p in (*PIPELINE_FILES, STATE_DIR)))
    diff = git(root, "-c", "core.quotepath=off", "diff", "--numstat", "--no-renames", base, *spec)
    new = git(root, "-c", "core.quotepath=off", "ls-files", "--others", "--exclude-standard", *spec)
    if diff.returncode != 0 or new.returncode != 0:
        return None
    changes = []
    for row in diff.stdout.splitlines():
        added, _, rest = row.partition("\t")
        removed, _, rel = rest.partition("\t")
        if rel:
            changes.append({"file": rel, "added": added, "removed": removed, "new": False})
    return changes + [{"file": rel, "new": True} for rel in new.stdout.splitlines() if rel and not is_artifact(rel)]


def _change_text(root: Path, change: dict) -> str:
    if not change["new"]:
        binary = change["added"] == "-"
        return f"{change['file']} " + ("(binary)" if binary else f"+{change['added']}/-{change['removed']}")
    try:
        data = (root / change["file"]).read_bytes()
    except OSError:
        return f"{change['file']} (new)"
    if b"\0" in data:
        return f"{change['file']} (new, binary)"
    lines = data.count(b"\n") + (1 if data and not data.endswith(b"\n") else 0)
    return f"{change['file']} +{lines} (new)"


def _epoch(at: Any) -> float | None:
    try:
        return _dt.datetime.strptime(str(at), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=_dt.timezone.utc).timestamp()
    except ValueError:
        return None


def changed_after(root: Path, changes: list[dict], at: Any, records: list[dict]) -> list[str]:
    since = _epoch(at)
    files = [str(r.get("file") or "") for r in records if r.get("kind") == "edit" and since is not None
             and str(r.get("ts") or "") > str(at)]
    for c in changes:
        path = root / c["file"]
        if since is None or (path.exists() and path.stat().st_mtime > since):
            files.append(c["file"])
    return list(dict.fromkeys(f for f in files if _project_file(f)))


def status_card(root: Path, state: dict, records: list[dict]) -> list[str]:
    from lib.hooks_session import next_step
    passed, total = features_counts(root)
    last = state.get("last_verification") if isinstance(state.get("last_verification"), dict) else {}
    changes = uncommitted_changes(root)
    if changes is None:
        changed = "unknown (git unavailable)"
    elif changes:
        changed = _shown([_change_text(root, c) for c in changes[:CARD_LIST_MAX]], len(changes)) + " (not committed yet)"
    else:
        changed = "nothing uncommitted"
    verified = f"{verification_summary(state)} (at {last.get('at') or 'unknown'})" if last else "nothing yet"
    unverified = ["uncommitted changes unknown (git unavailable)"] if changes is None else []
    if not last:
        if changes or total:
            unverified.append("no verification recorded yet")
    else:
        if not last.get("ok"):
            unverified.append("the last verification failed")
        after = changed_after(root, changes or [], last.get("at"), records)
        if after:
            unverified.append("changed after that verification: " + _shown(after))
    if total > passed:
        unverified.append(f"{total - passed} of {total} features not passed")
    unverified += [t for t in [retired_in(root, state.get("brief_id"))] if t]
    metrics = metrics_summary(root, records)
    review = metrics["last_review"]
    reviewed = (f"{len(review['reviewers_run'])} of {sum(len(v) for v in review.values())} reviewers ran"
                if review else "none yet")
    findings, recheck = open_findings(root)
    open_items = (f"{findings} open finding{'' if findings == 1 else 's'}"
                  + (f" ({recheck} to re-check at the next stop: the work changed after the review)" if recheck else "")
                  + f" | review: {reviewed} | drills: "
                  + (f"last run {metrics['last_drill']}" if metrics["last_drill"] else "none run yet")
                  + f" | phase {state.get('phase')} | brief {state.get('brief_id') or 'none'} | features {passed}/{total}")
    entry = last_progress_entry(root)
    next_text = str(entry.get("next") or "") if entry else ""
    if next_text in ("", "-"):
        next_text = next_step(state)
    values = (changed, verified, "; ".join(unverified) or "nothing", open_items, next_text)
    return [f"{label + ':':<12}{value}" for label, value in zip(("Changed", "Verified", "Unverified", "Open", "Next"), values)]


def cmd_status(args: Any) -> int:
    from lib.hooks_session import ledger_conflict
    root = resolve_root(args)
    require_initialized(root)
    state = load_state(root)
    passed, total = features_counts(root)
    last = state.get("last_verification") if isinstance(state.get("last_verification"), dict) else {}
    records = _metric_records(root)
    card = status_card(root, state, records)
    conflict = ledger_conflict(last_progress_entry(root), passed, total)
    data = {"root": str(root), "phase": state.get("phase"), "size": state.get("size"), "brief_id": state.get("brief_id"),
            "plan_critiqued": bool(state.get("plan_critiqued")), "features_passed": passed, "features_total": total,
            "last_verification": last or None, "open_findings": open_findings(root)[0],
            "metrics": metrics_summary(root, records), "allowlist": state.get("allowlist") or [],
            "stop_blocks": state["counters"].get("stop_blocks", 0),
            "last_verification_file": str(root / STATE_DIR / "last_verification.md"), "card": card, "conflict": conflict}
    output(args, data, "\n".join(([conflict] if conflict else []) + card))
    return 0


def _parse_value(raw: str | None) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def logged_state(root: Path) -> dict:
    from lib.plan import parse_files, plan_sections
    out: dict[str, Any] = {"phase": "idle", "size": None, "brief_id": None}
    planned = False
    for rec in load_jsonl(root / STATE_DIR / LOG_FILE):
        kind, why = rec.get("kind"), str(rec.get("reason") or "")
        if kind == "brief" and rec.get("action") == "begin":
            out.update(size=rec.get("size"), brief_id=rec.get("brief_id"))
            planned = False
        elif kind == "phase":
            out["phase"] = "accept" if rec.get("to") == "review" else rec.get("to")
            planned = planned or why == "plan approve"
            if why.startswith("accept: "):
                out.update(size=None, brief_id=None)
        elif kind == "state_set" and rec.get("key") in ("size", "brief_id"):
            out[rec["key"]] = rec.get("value")
            if rec.get("value") == "one-sentence":
                out["brief_id"] = None
    text = read_text(root / "BRIEF.md")
    fm, _ = split_frontmatter(text)
    approved = bool(out["brief_id"]) and fm.get("brief_id") == out["brief_id"] and fm.get("status") == "approved"
    plan = plan_sections(read_text(root / "PLAN.approved.md")).get("Files", "") if approved and planned else ""
    critique = root / STATE_DIR / "review" / f"plan-{out['brief_id']}" / "critique.md"
    out.update(size=(fm.get("size") or out["size"]) if approved else out["size"],
               brief_hash=sha256_text(text) if approved else None, allowlist=parse_files(plan),
               plan_critiqued=approved and critique.exists())
    return out


def state_repair(root: Path, args: Any) -> int:
    reason = str(getattr(args, "reason", None) or "").strip()
    if not reason:
        raise CliError("`state repair` requires --reason (logged for the owner)")
    try:
        state, unreadable = load_state(root), None
    except CliError as exc:
        state, unreadable = deep_merge(DEFAULT_STATE, {}), str(exc)
    logged = logged_state(root)
    if logged["phase"] not in PHASES:
        raise CliError(f"log.jsonl records the phase {logged['phase']!r}, which is not a phase; nothing was changed")
    if not unreadable and all(state.get(k) == logged[k] for k in ("phase", "size", "brief_id")):
        output(args, {"ok": True, "repaired": {}}, f"nothing to repair: state.json matches the log (phase "
               f"{state.get('phase')}, brief {state.get('brief_id') or 'none'})")
        return 0
    changes = {k: [state.get(k), v] for k, v in logged.items() if state.get(k) != v}
    text = (f"state repaired from the log and the approved files: phase {state.get('phase')} -> {logged['phase']}; "
            f"brief {logged['brief_id'] or 'none'}; size {logged['size'] or 'n/a'}; allowlist of "
            f"{len(logged['allowlist'])} path(s)" + ("; the file could not be read before" if unreadable else ""))
    state.update(logged)
    save_state(root, state)
    log_event(root, "state_repair", changes=changes, reason=reason, unreadable=unreadable)
    append_ledger(root, state["phase"], f"{text}; reason: {reason}")
    output(args, {"ok": True, "repaired": changes}, text)
    return 0


def cmd_state(args: Any) -> int:
    root = resolve_root(args)
    require_initialized(root)
    if args.action == "repair":
        return state_repair(root, args)
    state = load_state(root)
    if args.action == "get":
        if not args.key:
            output(args, state, json.dumps(state, indent=2))
            return 0
        value = _walk(state, str(args.key).split("."))
        output(args, {args.key: value}, json.dumps(value) if not isinstance(value, str) else value)
        return 0
    if not args.key or args.value is None:
        raise CliError("usage: errorlimit state set <key> <value> [--reason TEXT]")
    key, value, reason = str(args.key), _parse_value(args.value), getattr(args, "reason", None)
    if key not in SETTABLE:
        raise CliError(f"key {key!r} is not settable; settable keys: {', '.join(SETTABLE)}")
    previous = state.get(key)
    if key == "size":
        if value not in SIZES and value is not None:
            raise CliError("size must be one of " + ", ".join(SIZES))
        if value == "one-sentence":
            if not reason:
                raise CliError("`state set size one-sentence` requires --reason (logged for the owner)")
            state["counters"].update({"edits_per_file": {}})
            state.update({"size": value, "brief_id": None, "brief_hash": None, "allowlist": [], "plan_critiqued": False})
            if state.get("phase") == "idle":
                set_phase(root, state, "build", f"one-sentence change: {reason}")
            else:
                save_state(root, state)
            append_ledger(root, state["phase"], f"one-sentence change started: {reason}", next="edit, then stop")
        else:
            state[key] = value
            save_state(root, state)
    elif key == "phase":
        if value not in PHASES:
            raise CliError("phase must be one of " + ", ".join(PHASES))
        set_phase(root, state, value, f"state set phase: {reason or 'no reason given'}")
        append_ledger(root, value, f"phase set to {value} by `state set` ({reason or 'no reason given'})")
    else:
        state[key] = value
        save_state(root, state)
    log_event(root, "state_set", key=key, previous=previous, value=value, reason=reason)
    output(args, {"ok": True, "key": key, "value": value, "phase": state.get("phase")},
           f"{key} = {json.dumps(value)} (phase {state.get('phase')})")
    return 0


def cmd_ledger(args: Any) -> int:
    root = resolve_root(args)
    require_initialized(root)
    append_ledger(root, args.phase, args.note, next=getattr(args, "next_step", None))
    output(args, {"ok": True}, "ledger entry appended to PROGRESS.md and .errorlimit/ledger.jsonl")
    return 0


def _walk(data: Any, parts: list[str]) -> Any:
    for part in parts:
        data = data.get(part) if isinstance(data, dict) else None
    return data


def _typed(expected: Any, raw: str, key: str) -> Any:
    if expected is None or isinstance(expected, str):
        return raw
    value = _parse_value(raw)
    if isinstance(expected, bool):
        if not isinstance(value, bool):
            raise CliError(f"{key} expects true or false, got {raw!r}")
    elif isinstance(expected, (int, float)):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CliError(f"{key} expects a number, got {raw!r}")
    elif not isinstance(value, type(expected)):
        raise CliError(f"{key} expects a JSON {type(expected).__name__}, got {raw!r}")
    return value


def cmd_config(args: Any) -> int:
    root = resolve_root(args)
    require_initialized(root)
    path = root / STATE_DIR / "config.json"
    data = read_json(path, None)
    if not isinstance(data, dict):
        raise CliError(f"{path} is not valid JSON; fix it by hand, then rerun")
    effective = effective_config(data)
    if args.action == "get":
        value = _walk(effective, str(args.key).split(".")) if args.key else effective
        output(args, {args.key or "config": value}, json.dumps(value, indent=2, ensure_ascii=False))
        return 0
    if not args.key or args.value is None:
        raise CliError("usage: errorlimit config set <dotted.key> <value> [--reason TEXT], "
                       "for example: config set review.test_adequacy.enabled false")
    parts = str(args.key).split(".")
    fixed = _walk(FIXED, parts)
    if fixed is not None and not isinstance(fixed, dict):
        raise CliError(f"{args.key} is fixed at {json.dumps(fixed)} since errorlimit 0.3.3; it is not a setting")
    level = _walk(DEFAULT_CONFIG, parts[:-1])
    if not isinstance(level, dict) or parts[-1] not in level:
        known = ", ".join(sorted(level)) if isinstance(level, dict) else "none"
        raise CliError(f"unknown config key {args.key!r}; keys at that level: {known}")
    value = _typed(level[parts[-1]], str(args.value), args.key)
    if args.key in unapproved(root, {**effective, args.key: value}):
        raise CliError(f"{args.key} not set: errorlimit would not run {json.dumps(value)}: "
                       f"{shape_problem(args.key, str(value))} (rule: only recognised commands run). Use a plain "
                       "runner command.")
    target = data
    for part in parts[:-1]:
        if not isinstance(target.get(part), dict):
            target[part] = {}
        target = target[part]
    previous = target.get(parts[-1])
    target[parts[-1]] = value
    write_json(path, data)
    reason = getattr(args, "reason", None)
    log_event(root, "config_set", key=args.key, previous=previous, value=value, reason=reason)
    append_ledger(root, load_state(root).get("phase"),
                  f"config {args.key} set to {json.dumps(value)}" + (f" ({reason})" if reason else ""))
    output(args, {"ok": True, "key": args.key, "value": value, "previous": previous, "path": str(path)},
           f"{args.key} = {json.dumps(value)} (was {json.dumps(previous)}); written to {path}")
    return 0


def cmd_accept(args: Any) -> int:
    root = resolve_root(args)
    require_initialized(root)
    state = load_state(root)
    passed, total = features_counts(root)
    retired = retire_rejected(root, state.get("brief_id"), args.reason) if args.verdict == "reject" else ""
    record = {"verdict": args.verdict, "prediction": args.prediction, "reason": args.reason,
              "observation": getattr(args, "observation", None) or None,
              "brief_id": state.get("brief_id"), "phase_before": state.get("phase"),
              "features": f"{passed}/{total}", "verification": verification_summary(state)}
    append_metric(root, "accept", **record)
    log_event(root, "accept", **record)
    brief = root / "BRIEF.md"
    text = read_text(brief)
    fm, body = split_frontmatter(text)
    if fm:
        fm["status"] = "superseded"
        atomic_write(brief, render_frontmatter(fm) + body)
    state["counters"].update({"edits_per_file": {}})
    extra = {}
    if record["observation"]:
        extra["last_owner_observation"] = {"text": record["observation"], "at": now_iso(), "verdict": args.verdict,
                                           "brief_id": record["brief_id"]}
    set_phase(root, state, "idle", f"accept: {args.verdict}", size=None, brief_id=None, brief_hash=None,
              plan_critiqued=False, allowlist=[], **extra)
    note = f"owner verdict {args.verdict}: {args.reason}" + (f"; prediction: {args.prediction}" if args.prediction else "")
    if record["observation"]:
        note += f"; owner observation: {record['observation']}"
    if retired:
        note += f"; {retired}"
    append_ledger(root, "idle", note, brief_id=record["brief_id"], next="edit, then stop (verified at stop)")
    output(args, {"ok": True, **record, "phase": "idle", "retired": retired},
           f"verdict {args.verdict} recorded for {record['brief_id'] or 'no brief'}; phase -> idle"
           + (f"\n{retired}" if retired else ""))
    return 0


def owner_observation_line(state: dict) -> str:
    obs = state.get("last_owner_observation")
    if not isinstance(obs, dict) or not obs.get("text"):
        return "- Owner observation: none recorded (owner reports go through `errorlimit accept --observation`)"
    return (f"- Owner observation: \"{obs['text']}\" (reported by the owner at {obs.get('at')}, verdict "
            f"{obs.get('verdict')}; not a machine result)")
