from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from lib.core import load_config

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
BASELINE_NAME = "baseline.json"
STAGE_ORDER = ("tests", "hidden_tests", "typecheck", "lint", "recompute", "tests_changed_guard", "verify",
               "review:claude", "review:local", "review:remote", "review", "reproduced", "owner", "escape")


def load_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    rows.append(obj)
    except OSError:
        pass
    return rows


def _kind(rec: dict) -> str:
    return str(rec.get("kind") or rec.get("event") or rec.get("type") or "").lower()


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _verify_hits(rec: dict) -> set[str]:
    hits: set[str] = set()
    for key, stage in (("tests", "tests"), ("visible", "tests"), ("visible_tests", "tests"),
                       ("hidden", "hidden_tests"), ("hidden_tests", "hidden_tests")):
        sub = rec.get(key)
        if isinstance(sub, dict) and (_num(sub.get("failed")) or _num(sub.get("errors"))):
            hits.add(stage)
    if _num(rec.get("visible_failed")) or _num(rec.get("visible_errors")):
        hits.add("tests")
    if _num(rec.get("hidden_failed")) or _num(rec.get("hidden_errors")):
        hits.add("hidden_tests")
    for key in ("typecheck", "lint"):
        sub = rec.get(key)
        if rec.get(f"{key}_ok") is False or (isinstance(sub, dict) and sub.get("ok") is False):
            hits.add(key)
    if not hits and rec.get("ok") is False:
        hits.add("verify")
    return hits


def _ratio(num: float, den: float) -> str:
    return f"{num / den:.0%} ({int(num)}/{int(den)})" if den else "n/a"


def _pct(num: int, den: int) -> str:
    return f"{100 * num / den:.0f}% ({num}/{den})" if den else "n/a"


def load_baseline(root: Path, evals_dir: Path | None = None) -> tuple[dict | None, str | None]:
    try:
        cfg_path = str(load_config(root).get("baseline_path") or "")
    except Exception:
        cfg_path = ""
    candidates = [Path(cfg_path).expanduser()] if cfg_path else []
    if evals_dir:
        candidates.append(Path(evals_dir) / "baseline" / BASELINE_NAME)
    candidates.append(PLUGIN_ROOT.parents[1] / "evals" / "baseline" / BASELINE_NAME)
    for path in candidates:
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data, str(path)
    return None, None


def baseline_rows(base: dict | None, now: dict, path: str | None) -> list[tuple[str, str, str]]:
    return []


FLAG_MIN_RUNS = 10


def critic_scorecard(reviews: list[dict], reproductions: list[dict], drills: list[dict]) -> list[dict]:
    rows: dict[str, dict] = defaultdict(lambda: {"runs": 0, "failed": 0, "not_run": 0, "void": 0, "nominated": 0,
                                                 "reproduced": 0, "not_reproduced": 0, "promoted": 0, "planted": 0,
                                                 "unique": 0, "seconds": 0.0})
    for r in reviews:
        for key, field in (("runs", "reviewers_run"), ("failed", "reviewers_failed"), ("not_run", "reviewers_not_run"),
                           ("void", "reviewers_void")):
            for name in r.get(field) or []:
                rows[str(name)][key] += 1
        for key, field in (("nominated", "nominated_by_reviewer"), ("promoted", "promoted_by_reviewer"),
                           ("seconds", "elapsed_by_reviewer")):
            for name, n in (r.get(field) or {}).items():
                rows[str(name)][key] += _num(n)
    for r in reproductions:
        if r.get("reviewer") and r.get("reproduced") is True:
            rows[str(r["reviewer"])]["reproduced"] += 1
        elif r.get("reviewer") and r.get("reproduced") is False:
            rows[str(r["reviewer"])]["not_reproduced"] += 1
    for d in drills:
        hits = [s.split(":", 1)[1] for s, v in (d.get("stages") or {}).items() if s.startswith("review:") and v is True]
        for name in hits:
            rows[name]["planted"] += 1
        if len(hits) == 1:
            rows[hits[0]]["unique"] += 1
    out = []
    for name in sorted(rows):
        row = rows[name]
        flag = row["runs"] >= FLAG_MIN_RUNS and row["reproduced"] == 0 and row["unique"] == 0
        out.append({"critic": name, **{k: int(v) for k, v in row.items() if k != "seconds"},
                    "minutes": round(row["seconds"] / 60, 1), "flagged": flag,
                    "note": (f"flag: nothing reproduced and no unique planted-bug catch in {row['runs']} runs; "
                             "consider switching it off") if flag else ""})
    return out


def format_critic_table(rows: list[dict]) -> str:
    if not rows:
        return "critics: no review records yet"
    cols = ("critic", "runs", "failed", "not_run", "void", "nominated", "reproduced", "not_reproduced", "promoted",
            "planted", "unique", "minutes")
    table = [cols] + [tuple(str(r[c]) for c in cols) for r in rows]
    widths = [max(len(t[i]) for t in table) for i in range(len(cols))]
    lines = ["  ".join(c.ljust(widths[i]) for i, c in enumerate(t)) for t in table]
    lines.insert(1, "  ".join("-" * w for w in widths))
    lines += [f"{r['critic']}: {r['note']}" for r in rows if r["flagged"]]
    return "\n".join(lines)


def compute_report(root: Path, evals_dir: Path | None = None) -> dict:
    root = Path(root)
    state_dir = root / ".errorlimit"
    metrics = load_jsonl(state_dir / "metrics.jsonl")
    ledger = load_jsonl(state_dir / "ledger.jsonl")
    log = load_jsonl(state_dir / "log.jsonl")
    by: dict[str, list[dict]] = defaultdict(list)
    for rec in metrics:
        by[_kind(rec)].append(rec)

    stage = Counter()
    for rec in by["verify"]:
        for s in _verify_hits(rec):
            stage[s] += 1
    promoted_total = 0
    for rec in by["review"]:
        promoted_total += int(_num(rec.get("promoted")))
        for name, n in (rec.get("promoted_by_reviewer") or {}).items():
            stage[f"review:{name}"] += int(_num(n))
    stage["review"] = promoted_total
    stage["reproduced"] = sum(1 for rec in by["reproduce"] if rec.get("reproduced") is True)
    for rec in by["defect"]:
        stage[str(rec.get("stage") or "unknown")] += 1
    rejects = [e for e in ledger if e.get("phase") == "accept" and str(e.get("verdict", "")).lower() == "reject"]
    rejects += [r for r in by["accept"] if str(r.get("verdict", "")).lower() == "reject"]
    stage["owner"] = len(rejects)
    escapes = len(by["escape"]) + sum(1 for e in ledger if e.get("phase") == "escape" or str(e.get("note", "")).upper().startswith("ESCAPE"))
    escapes += sum(1 for rec in by["defect"] if rec.get("stage") == "escape")
    stage["escape"] = escapes
    caught = sum(v for k, v in stage.items() if k not in ("escape", "verify", "review"))
    caught = max(caught, promoted_total)
    escape_rate = escapes / (escapes + caught) if (escapes + caught) else None

    drill_hits: Counter = Counter()
    drill_totals: Counter = Counter()
    drills = [r for r in by["drill"] if r.get("verdict") in ("caught", "missed")]
    for rec in drills:
        for s, hit in (rec.get("stages") or {}).items():
            if hit is None:
                continue
            drill_totals[s] += 1
            drill_hits[s] += 1 if hit else 0

    reversals: Counter = Counter()
    for rec in by["reversal"]:
        reversals[str(rec.get("gate") or "unknown")] += 1
    for e in ledger:
        if e.get("phase") == "reversal":
            m = re.search(r"gate=(\w+)", str(e.get("note", "")))
            reversals[m.group(1) if m else "unknown"] += 1

    asks: Counter = Counter()
    approved: Counter = Counter()
    for rec in metrics + log:
        if str(rec.get("decision", "")).lower() == "ask":
            cls = str(rec.get("class") or rec.get("rule") or "unclassified")
            asks[cls] += 1
            if rec.get("approved") is True:
                approved[cls] += 1

    runs: dict[str, list[bool]] = defaultdict(list)
    for rec in by["verify"]:
        if "ok" in rec:
            runs[str(rec.get("brief_id") or "no-brief")].append(bool(rec["ok"]))
    all_pass = sum(1 for v in runs.values() if v and all(v))
    flaky = sum(1 for v in runs.values() if v and any(v) and not all(v))

    canary = list(by["canary"])
    if evals_dir:
        canary += load_jsonl(Path(evals_dir) / "canary" / "results.jsonl")
    canary.sort(key=lambda r: str(r.get("ts", "")))
    last_canary = canary[-1] if canary else None
    band = [int(_num(r.get("passed"))) for r in canary[-10:]]

    briefs = by["brief"] + by["translator"] + by["brief_finalize"]
    q_total = sum(_num(r.get("questions")) for r in briefs)
    q_default = sum(_num(r.get("answered_default") or r.get("defaults_accepted")) for r in briefs)
    t_defaults = sum(_num(r.get("translator_defaults") or r.get("assumptions_default")) for r in briefs)

    loops = by["loop"]
    prompts = by["prompt"]
    classes: Counter = Counter(c for r in prompts for c in (r.get("classes") or []) if isinstance(c, str))
    corrections = sum(1 for e in ledger if str(e.get("phase", "")).lower() == "correction")

    cost = sum(_num(r.get("cost_usd")) for r in by["review"])
    minutes = sum(_num(r.get("elapsed_s")) for r in by["review"]) / 60
    failures: Counter = Counter()
    for r in by["review"]:
        for name in r.get("reviewers_failed") or []:
            failures[str(name)] += 1
    packet_chars = [_num(r.get("packet_chars")) for r in by["review"] if r.get("packet_chars") is not None]
    dropped_runs = sum(1 for r in by["review"] if r.get("dropped"))
    refused = sum(1 for r in by["reproduce"] if r.get("refused"))

    rows = [
        ("escape rate", f"{escape_rate:.0%}" if escape_rate is not None else "n/a",
         f"{escapes} escapes / {escapes + caught} defects found at any stage"),
        ("stage defect-removal counts", "; ".join(f"{s}={stage[s]}" for s in STAGE_ORDER if stage.get(s)) or "none recorded",
         "defects caught per stage (verify, review, reproduce, owner, escape records)"),
        ("planted-bug detection", "; ".join(f"{s} {drill_hits[s]}/{drill_totals[s]}" for s in sorted(drill_totals)) or "no drills run",
         f"{len(drills)} drill(s); recall bound from above, planted bugs are easier than natural ones"),
        ("reversals per gate", "; ".join(f"{g}={n}" for g, n in sorted(reversals.items())) or "none recorded",
         "a gate that never fires and is never reversed is a removal candidate"),
        ("approvals per action class", "; ".join(f"{c}: asked {asks[c]}" + (f", approved {approved[c]}" if approved[c] else "") for c in sorted(asks)) or "no ask prompts recorded",
         "a flat 100% approval on a high-blast-radius class means the gate is broken"),
        ("pass^k", f"{all_pass} of {len(runs)} briefs k-of-k; {flaky} flaky" if runs else "no verify records",
         "k = verify runs per brief; a check that passes once and fails once is unverified"),
        ("canary", (f"{int(_num(last_canary.get('passed')))}/{int(_num(last_canary.get('total')))} on {last_canary.get('ts', '?')}; "
                    f"band last {len(band)} runs {min(band)}-{max(band)}") if last_canary else "never run",
         "a drop beyond the run-to-run band pauses trust in the model"),
        ("translator", (f"{q_total / len(briefs):.1f} questions/brief; default accepted {_ratio(q_default, q_total)}; "
                        f"{t_defaults / len(briefs):.1f} translator defaults/brief") if briefs else "no brief records",
         "a question answered with the default >90% of the time is a candidate to drop"),
        ("cost per prevented escape", (f"${cost:.2f} and {minutes:.0f} min of review per {promoted_total} promoted finding(s)"
                                       + (f" = ${cost / promoted_total:.2f} each" if promoted_total else "")) if by["review"] else "no reviews",
         "claude -p cost estimates plus wall time; promoted findings stand in for prevented escapes"),
        ("usage notes", f"{len(by['review'])} reviews; reviewer failures {dict(failures) or 'none'}; "
                        f"mean packet {sum(packet_chars) / len(packet_chars):.0f} chars; {dropped_runs} run(s) dropped hunks; "
                        f"{len(by['reproduce'])} reproductions ({refused} refused); {len(by['gen_tests'])} gen-tests runs"
                        if by["review"] or by["reproduce"] else "no review activity",
         "from review, reproduce and gen-tests records"),
    ]
    per_brief = len(loops) / max(1, len(briefs))
    rows += [
        ("loops per brief", f"{len(loops)} loop(s) over {len(briefs)} brief(s) = {per_brief:.1f} per brief" if loops or briefs
         else "none recorded", "repeated-edit limit crossings (recorded, not stopped since 0.3.28)"),
        ("owner corrections", f"{corrections} logged with `ledger append --phase correction`; regression-type prompts "
                              f"{_pct(classes['regression'], len(prompts))}",
         "corrections are the owner's main verification channel (14% of past prompts said still / again / same)"),
        ("prompt classes", (f"continue {_pct(classes['continue'], len(prompts))}; done {_pct(classes['done'], len(prompts))}; "
                            f"regression {_pct(classes['regression'], len(prompts))}; status {_pct(classes['status'], len(prompts))}")
         if prompts else "no prompts recorded", "counted by the user-prompt hook; never the text"),
    ]
    baseline, baseline_path = load_baseline(root, evals_dir)
    now = {"continue": _pct(classes["continue"], len(prompts)), "regression": _pct(classes["regression"], len(prompts)),
           "questions": f"{q_total / len(briefs):.1f} questions/brief" if briefs else "no brief records",
           "default": _ratio(q_default, q_total) if q_total else "n/a",
           "reversal": f"{sum(reversals.values())} reversal(s) over {len(briefs)} brief(s)",
           "escape": f"{escape_rate:.0%} ({escapes}/{escapes + caught})" if escape_rate is not None else "n/a",
           "loops": f"{per_brief:.1f} per brief ({len(loops)} loops)",
           "corrections": f"{corrections} logged; regression-type prompts {_pct(classes['regression'], len(prompts))}"}
    rows += baseline_rows(baseline, now, baseline_path)
    critics = critic_scorecard(by["review"], by["reproduce"], drills)
    return {"rows": [{"metric": m, "value": v, "basis": b} for m, v, b in rows], "critics": critics,
            "numbers": {"escapes": escapes, "caught": caught, "escape_rate": escape_rate, "stages": dict(stage),
                        "drill_hits": dict(drill_hits), "drill_totals": dict(drill_totals), "reversals": dict(reversals),
                        "asks": dict(asks), "approved": dict(approved), "pass_k": {k: v for k, v in runs.items()},
                        "canary_last": last_canary, "canary_band": band, "briefs": len(briefs), "questions": q_total,
                        "questions_default": q_default, "review_cost_usd": cost, "review_minutes": minutes,
                        "promoted_total": promoted_total, "loops": len(loops), "prompt_classes": dict(classes),
                        "prompts": len(prompts), "corrections": corrections},
            "baseline": {"path": baseline_path, "now": now},
            "sources": {"metrics": len(metrics), "ledger": len(ledger), "log": len(log)}}


def format_table(rows: list[dict]) -> str:
    cols = ("metric", "value", "basis")
    widths = [max(len(c), *(len(str(r[c])) for r in rows)) for c in cols] if rows else [6, 5, 5]
    widths = [min(w, cap) for w, cap in zip(widths, (44, 120, 70))]

    def cell(text: str, width: int) -> str:
        text = str(text)
        return (text[: width - 1] + "~") if len(text) > width else text.ljust(width)

    lines = ["  ".join(cell(c, widths[i]) for i, c in enumerate(cols)), "  ".join("-" * w for w in widths)]
    for r in rows:
        lines.append("  ".join(cell(r[c], widths[i]) for i, c in enumerate(cols)))
    return "\n".join(lines)
