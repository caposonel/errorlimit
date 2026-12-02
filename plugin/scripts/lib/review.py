from __future__ import annotations

import json
import re
import shutil
import tempfile
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from lib.core import (CliError, append_metric, atomic_write, git, load_config, load_state, log_event, now_iso, read_json,
                      save_state)
from lib.drill import execute_reproduction
from lib.housekeeping import sweep_stale_temp
from lib.review_clients import (extract_json, normalize_findings, run_claude_reviewer,  # noqa: F401 (public API re-export)
                                run_headless_agent)
from lib.review_packet import build_packet
from lib import review_critics as panel

__all__ = ["register", "run_review", "run_headless_agent", "build_packet", "weigh_findings"]

LINE_WINDOW, JACCARD_MIN, MAX_ROUNDS = 5, 0.5, 2
SEV_RANK = {"high": 3, "medium": 2, "low": 1}
STOPWORDS = {"the", "and", "for", "with", "that", "this", "from", "when", "which", "does", "not", "are", "its",
             "into", "than", "then", "but", "can", "will", "would", "should", "may", "there", "has", "have"}


def _tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_]+", (text or "").lower()) if len(t) > 2 and t not in STOPWORDS}


def jaccard(a: str, b: str) -> float:
    ta, tb = _tokens(a), _tokens(b)
    return len(ta & tb) / len(ta | tb) if (ta | tb) else 0.0


def parse_location(location: str) -> tuple[str, int | None]:
    text = (location or "").strip().replace("\\", "/")
    m = re.match(r"^(?P<path>[^\s:#(]+)(?:\s*[:#(]\s*(?:L|line\s*)?(?P<line>\d+))?", text, re.I)
    if not m or not m.group("path"):
        return "", None
    path = m.group("path")
    while path.startswith("./"):
        path = path[2:]
    if path[:2] in ("a/", "b/"):
        path = path[2:]
    line = int(m.group("line")) if m.group("line") else None
    if line is None:
        m2 = re.search(r"\bline\s+(\d+)", text, re.I)
        line = int(m2.group(1)) if m2 else None
    return path, line


def _same_file(p1: str, p2: str) -> bool:
    return bool(p1 and p2) and (p1 == p2 or p1.endswith("/" + p2) or p2.endswith("/" + p1))


def same_location(f1: dict, f2: dict) -> bool:
    p1, l1 = parse_location(f1.get("location", ""))
    p2, l2 = parse_location(f2.get("location", ""))
    if not _same_file(p1, p2):
        return False
    if l1 is None and l2 is None:
        return True
    return l1 is not None and l2 is not None and abs(l1 - l2) <= LINE_WINDOW


def similar(f1: dict, f2: dict) -> bool:
    return same_location(f1, f2) and jaccard(f1.get("claim", ""), f2.get("claim", "")) > JACCARD_MIN


def weigh_findings(findings_by_reviewer: dict[str, list[dict]], families: dict[str, str]) -> dict:
    flat: list[dict] = []
    for reviewer, items in (findings_by_reviewer or {}).items():
        for n, f in enumerate(items or [], 1):
            g = dict(f)
            g.setdefault("id", f"{reviewer}:F{n}")
            g.update(reviewer=reviewer, family=families.get(reviewer, reviewer))
            g.setdefault("reproduced", None)
            g.setdefault("reproduction", None)
            g.setdefault("severity", "medium")
            flat.append(g)
    kept: list[dict] = []
    collapsed = 0
    for f in flat:
        dup = next((k for k in kept if k["family"] == f["family"] and similar(k, f)), None)
        if dup is None:
            kept.append(f)
            continue
        collapsed += 1
        dup.setdefault("duplicates", []).append(f["id"])
        dup.setdefault("duplicate_reviewers", []).append(f["reviewer"])
        if f.get("reproduced") is True:
            dup["reproduced"] = True
        if not dup.get("reproduction") and f.get("reproduction"):
            dup["reproduction"] = f["reproduction"]
    parent = list(range(len(kept)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for i in range(len(kept)):
        for j in range(i + 1, len(kept)):
            if kept[i]["family"] != kept[j]["family"] and similar(kept[i], kept[j]):
                parent[find(i)] = find(j)
    clusters: dict[int, list[dict]] = defaultdict(list)
    for i, f in enumerate(kept):
        clusters[find(i)].append(f)
    promoted, advisory = [], []
    for members in clusters.values():
        fams = sorted({m["family"] for m in members})
        reporters = sorted({m["reviewer"] for m in members} | {r for m in members for r in m.get("duplicate_reviewers", [])})
        lead = max(members, key=lambda m: (SEV_RANK.get(m.get("severity"), 2), m.get("confidence") or 0))
        entry = dict(lead)
        flags = [m.get("reproduced") for m in members]
        entry.update(reporters=reporters, families=fams, members=[m["id"] for m in members], status="open",
                     reproduced=True if True in flags else (False if False in flags else None),
                     reproduction=lead.get("reproduction") or next((m["reproduction"] for m in members if m.get("reproduction")), None))
        advisory_only = set(reporters) <= set(panel.ADVISORY)
        basis = [] if advisory_only else (
            (["reproduced"] if entry["reproduced"] is True else []) + (["cross-family"] if len(fams) >= 2 else []))
        entry["basis"] = "+".join(basis) if basis else (
            "advisory critic" if advisory_only else "same-family-only" if lead.get("duplicates") else "single-source")
        entry["promoted"] = bool(basis)
        (promoted if basis else advisory).append(entry)
    key = lambda e: (-SEV_RANK.get(e.get("severity"), 2), -(e.get("confidence") or 0), e["id"])  # noqa: E731
    promoted.sort(key=key)
    advisory.sort(key=key)
    return {"promoted": promoted, "advisory": advisory, "collapsed": collapsed,
            "unanimous_clean": bool(findings_by_reviewer) and not any(findings_by_reviewer.values()),
            "families_seen": sorted({families.get(r, r) for r in (findings_by_reviewer or {})})}


def _status(res: dict) -> str:
    if res.get("ok"):
        return "ran"
    if res.get("skipped") or res.get("unavailable"):
        return "not_run"
    return "failed"


def _dispatch(name: str, root: Path, cfg: dict, packet: dict, cap: int) -> dict:
    variant = packet["variants"].get(f"{panel.critic_variant(name)}@{cap}") or {"path": packet["path"]}
    path = Path(variant["path"])
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if name == "claude":
        return run_claude_reviewer(root, cfg, Path(packet["path"]))
    if name in panel.ALL_CRITICS:
        return panel.run_critic(name, root, cfg, path, text)
    return {"reviewer": name, "family": name, "ok": False, "error": f"unknown reviewer {name!r}", "findings": []}


def _repro_word(f: dict) -> str:
    if f.get("reproduced") is True:
        return "yes"
    if f.get("reproduced") is False:
        return "no"
    return "not run" if f.get("reproduction") else "none given"


def format_findings_table(promoted: list[dict], advisory: list[dict]) -> str:
    rows = [("finding", "who", "reproduced")]
    for tag, items in (("PROMOTED", promoted), ("advisory", advisory)):
        for f in items:
            rows.append((f"[{tag}] {f['id']} {f.get('claim', '')[:72]} ({f.get('location') or 'no location'})",
                         "+".join(f.get("reporters") or [str(f.get("reviewer"))]), _repro_word(f)))
    widths = [min(96, max(len(r[i]) for r in rows)) for i in range(3)]
    out = ["  ".join(c[: widths[i]].ljust(widths[i]) for i, c in enumerate(r)) for r in rows]
    out.insert(1, "  ".join("-" * w for w in widths))
    return "\n".join(out)


def _spawn_instruction(run_dir: Path, packet_path: str, lead: str = "Nested `claude -p` is not available here.",
                       reviewer: str = "claude") -> str:
    out = run_dir / f"{reviewer}.findings.json"
    if reviewer == "claude":
        return (lead + " In this session, spawn the `reviewer` subagent with the "
                f"prompt: 'Review the packet at {packet_path} following the reviewer instructions; write the JSON findings "
                f"list to {out} and reply with only that path.' Then run "
                f"`errorlimit review --ingest {out} --reviewer claude`.")
    return (lead + f" For the {reviewer} critic, spawn the `critic` subagent with the prompt in "
            f"{run_dir / f'prompt-{reviewer}.md'} (packet: {packet_path}); write its JSON findings list to {out}, then run "
            f"`errorlimit review --ingest {out} --reviewer {reviewer}`.").strip()


def _variant_path(packet: dict, name: str, cap: int | None) -> str:
    return (packet.get("variants", {}).get(f"{panel.critic_variant(name)}@{cap}") or {}).get("path") or packet["path"]


def _reweigh(record: dict) -> dict:
    by: dict[str, list[dict]] = defaultdict(list)
    for name, info in (record.get("reviewers") or {}).items():
        if info.get("ok"):
            by[name] = []
    for f in record.get("raw_findings", []):
        by[f["reviewer"]].append(f)
    families = {name: info.get("family", name) for name, info in (record.get("reviewers") or {}).items()}
    for name in by:
        families.setdefault(name, "anthropic" if name == "claude" or name in panel.CLAUDE_CRITICS else name)
    weighed = weigh_findings(by, families)
    record.update(promoted=weighed["promoted"], advisory=weighed["advisory"], collapsed=weighed["collapsed"],
                  unanimous_clean=weighed["unanimous_clean"], findings=weighed["promoted"] + weighed["advisory"])
    return weighed


def _save_run(root: Path, run_dir: Path, record: dict) -> None:
    atomic_write(run_dir / "findings.json", json.dumps(record, indent=1, default=str))
    atomic_write(root / ".errorlimit" / "review" / "latest.json", json.dumps({
        "run_id": record["run_id"], "dir": str(run_dir), "findings_path": str(run_dir / "findings.json"),
        "promoted": len(record["promoted"]), "advisory": len(record["advisory"]), "ts": now_iso()}, indent=1))
    from lib.hooks_session import work_fingerprint
    state = load_state(root)
    state["last_review"] = {"run_id": record["run_id"], "ts": now_iso(), "promoted": len(record["promoted"]),
                            "advisory": len(record["advisory"]), "reviewers_run": record.get("reviewers_run", []),
                            "reviewers_failed": record.get("reviewers_failed", []),
                            "fp": work_fingerprint(root),
                            "tree": work_tree(root)}
    save_state(root, state)


def work_tree(root: Path) -> str | None:
    from lib.bash_rules import is_artifact
    from lib.folder_sessions import PIPELINE_PATHSPEC
    own = [p.split(")", 1)[1] for p in PIPELINE_PATHSPEC if p.startswith(":(exclude)")]
    with tempfile.TemporaryDirectory() as tmp:
        index, listing = Path(tmp) / "index", Path(tmp) / "untracked"
        real = Path(root) / git(root, "rev-parse", "--git-path", "index").stdout.strip()
        steps = [("rm", "--cached", "-q", "--ignore-unmatch", "--", *own)]
        if real.is_file():
            shutil.copy2(real, index)
            steps.insert(0, ("add", "-u", "--", *PIPELINE_PATHSPEC))
        untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", *PIPELINE_PATHSPEC).stdout
        listing.write_text("\0".join(p for p in untracked.split("\0") if p and not is_artifact(p)), encoding="utf-8")
        if listing.stat().st_size:
            steps.append(("--literal-pathspecs", "add", "--pathspec-from-file", str(listing), "--pathspec-file-nul"))
        for args in [*steps, ("write-tree",)]:
            proc = git(root, *args, env={"GIT_INDEX_FILE": str(index)})
            if proc.returncode != 0:
                return None
        return proc.stdout.strip() or None


def _auto_reproduce(root: Path, cfg: dict, findings_by: dict, run_id: str, limit: int, timeout_s: int) -> list[dict]:
    results = []
    for name, items in findings_by.items():
        if name in panel.ADVISORY:
            continue
        for f in items:
            if limit <= 0:
                return results
            if (f.get("reproduction") or {}).get("type") in ("test", "command"):
                rr = execute_reproduction(root, f, cfg, timeout_s)
                f["reproduced"], f["reproduction_result"] = rr["reproduced"], {k: rr[k] for k in ("summary", "refused", "reason", "exit_code")}
                results.append(rr)
                limit -= 1
                append_metric(root, "reproduce", finding_id=f["id"], reviewer=name, reproduced=rr["reproduced"],
                              refused=rr["refused"], run_id=run_id, auto=True)
    return results


def _summary(record: dict, reviewers_run: list, reviewers_failed: list) -> str:
    n_p, n_a = len(record["promoted"]), len(record["advisory"])
    text = f"{n_p} promoted, {n_a} advisory ({record['collapsed']} collapsed) from {', '.join(reviewers_run) or 'no reviewer'}"
    errors = record.get("reviewers") or {}
    for label, names in (("failed", reviewers_failed), ("not run", record.get("reviewers_not_run") or [])):
        if names:
            text += f"; {label}: " + ", ".join(f"{n} ({(errors.get(n) or {}).get('error') or 'no detail'})" for n in names)
    if record.get("unanimous_clean"):
        text += "; zero findings from every reviewer is not a pass: the executable checks decide"
    return text


def run_review(root: Path, which: list[str] | None = None, *, force: bool = False, auto_reproduce: bool | None = None,
               packet_only: bool = False, max_reproductions: int = 3, repro_timeout_s: int = 120, note: str = "") -> dict:
    root = Path(root)
    swept = sweep_stale_temp()
    if swept:
        log_event(root, "housekeeping", problems=swept[:5])
    cfg, state = load_config(root), load_state(root)
    review_cfg = cfg.get("review") or {}
    which = list(which) if which else panel.default_critics(cfg, state)
    brief_id = state.get("brief_id") or "no-brief"
    rounds = int((state.get("review_rounds") or {}).get(brief_id, 0))
    base = {"ok": False, "promoted": [], "advisory": [], "findings_path": "", "summary": "", "reviewers_run": [],
            "reviewers_failed": [], "run_id": None, "packet": None, "collapsed": 0, "capped": False,
            "nested_supported": True, "brief_id": brief_id, "round": rounds + 1, "which": which}
    if rounds >= MAX_ROUNDS and not force and not packet_only:
        log_event(root, "review", action="capped", brief_id=brief_id, rounds=rounds)
        return {**base, "ok": True, "capped": True, "round": rounds,
                "summary": f"review round cap reached ({rounds} of {MAX_ROUNDS}) for brief {brief_id}; "
                           "further findings are advisory only (use --force to run another round)"}
    max_chars = int(review_cfg.get("max_packet_chars") or 60000)
    caps = dict.fromkeys(which, max_chars)
    packet = build_packet(root, max_chars, sorted({(panel.critic_variant(n), c) for n, c in caps.items()}), note)
    run_dir, run_id = Path(packet["dir"]), packet["run_id"]
    base.update(run_id=run_id, packet=packet["path"], findings_path=str(run_dir / "findings.json"), packet_chars=packet["chars"],
                dropped=packet["dropped"])
    record: dict[str, Any] = {"run_id": run_id, "ts": now_iso(), "brief_id": brief_id, "round": rounds + 1, "packet": packet,
                              "reviewers": {}, "raw_findings": [], "promoted": [], "advisory": [], "findings": [], "collapsed": 0,
                              "reproductions": [], "reviewers_run": [], "reviewers_failed": []}
    if packet_only:
        _save_run(root, run_dir, record)
        return {**base, "ok": True, "summary": f"packet written: {packet['path']} ({packet['chars']} chars, {len(packet['dropped'])} dropped)",
                "spawn_instruction": _spawn_instruction(run_dir, packet["path"], "Packet written; no reviewer was run.")}
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=max(1, len(which))) as pool:
        results = [f.result() for f in [pool.submit(_dispatch, n, root, cfg, packet, caps[n]) for n in which]]
    for name, res in zip(which, results):
        atomic_write(run_dir / f"{name}.raw.txt", res.get("raw") or "")
        if res.get("prompt"):
            atomic_write(run_dir / f"prompt-{name}.md", res["prompt"])
        record["reviewers"][name] = {k: res.get(k) for k in ("family", "ok", "error", "unavailable", "skipped", "elapsed_s",
                                                              "model", "nested_supported", "meta", "command")}
        record["reviewers"][name]["status"] = _status(res)
        record["raw_findings"].extend(res.get("findings") or [])
    findings_by = {n: [f for f in record["raw_findings"] if f["reviewer"] == n] for n, r in record["reviewers"].items() if r["ok"]}
    if auto_reproduce is None:
        auto_reproduce = bool(review_cfg.get("auto_reproduce", True))
    if auto_reproduce:
        record["reproductions"] = _auto_reproduce(root, cfg, findings_by, run_id, max_reproductions, repro_timeout_s)
    record["reviewers_run"] = [n for n, r in record["reviewers"].items() if r["ok"]]
    record["reviewers_failed"] = [n for n, r in record["reviewers"].items() if r["status"] == "failed"]
    record["reviewers_not_run"] = [n for n, r in record["reviewers"].items() if r["status"] == "not_run"]
    _reweigh(record)
    _save_run(root, run_dir, record)
    head = git(root, "rev-parse", "HEAD").stdout.strip() or None
    state = load_state(root)
    if record["reviewers_run"]:
        state.setdefault("review_rounds", {})[brief_id] = rounds + 1
        if head:
            state["last_review_commit"] = head
    save_state(root, state)
    cost = sum(float((r.get("meta") or {}).get("total_cost_usd") or 0) for r in record["reviewers"].values())
    promoted_by = {n: sum(1 for e in record["promoted"] if n in e.get("reporters", [])) for n in record["reviewers_run"]}
    nominated_by = {n: sum(1 for f in record["raw_findings"] if f.get("reviewer") == n) for n in record["reviewers_run"]}
    append_metric(root, "review", run_id=run_id, brief_id=brief_id, round=rounds + 1, reviewers_run=record["reviewers_run"],
                  reviewers_failed=record["reviewers_failed"], reviewers_not_run=record["reviewers_not_run"],
                  promoted=len(record["promoted"]), advisory=len(record["advisory"]),
                  collapsed=record["collapsed"], promoted_by_reviewer=promoted_by, nominated_by_reviewer=nominated_by,
                  elapsed_by_reviewer={n: r.get("elapsed_s") for n, r in record["reviewers"].items()},
                  families={n: r.get("family") for n, r in record["reviewers"].items()}, packet_chars=packet["chars"],
                  dropped=len(packet["dropped"]), elapsed_s=round(time.time() - t0, 1), cost_usd=round(cost, 4),
                  unanimous_clean=record.get("unanimous_clean", False))
    log_event(root, "review", run_id=run_id, promoted=len(record["promoted"]), advisory=len(record["advisory"]),
              reviewers_failed=record["reviewers_failed"])
    claude_runs = {n: r for n, r in record["reviewers"].items() if r.get("family") == "anthropic"}
    unnested = sorted(n for n, r in claude_runs.items() if r.get("nested_supported") is False)
    nested = False if unnested else True
    out = {**base, "ok": not record["promoted"] and bool(record["reviewers_run"]), "promoted": record["promoted"],
           "advisory": record["advisory"], "collapsed": record["collapsed"], "reviewers_run": record["reviewers_run"],
           "reviewers_failed": record["reviewers_failed"], "nested_supported": nested is not False,
           "reviewer_errors": {n: record["reviewers"][n].get("error") for n in record["reviewers_failed"]},
           "unanimous_clean": record.get("unanimous_clean", False), "summary": _summary(record, record["reviewers_run"], record["reviewers_failed"]),
           "table": format_findings_table(record["promoted"], record["advisory"])}
    if nested is False:
        out["spawn_instruction"] = " ".join(_spawn_instruction(run_dir, _variant_path(packet, n, caps.get(n)), reviewer=n,
                                                               lead="Nested `claude -p` is not available here." if i == 0 else "")
                                            for i, n in enumerate(unnested))
        out["summary"] += ". " + out["spawn_instruction"]
    return out


def _load_run(root: Path, run_id: str | None) -> tuple[Path, dict]:
    review_dir = root / ".errorlimit" / "review"
    if run_id:
        run_dir = review_dir / run_id
    else:
        latest = read_json(review_dir / "latest.json", {}) or {}
        run_dir = Path(latest.get("dir") or "")
    record = read_json(run_dir / "findings.json", None) if run_dir and run_dir.is_dir() else None
    if not isinstance(record, dict):
        raise CliError("no review run found; run `errorlimit review` first" + (f" (run {run_id} missing)" if run_id else ""))
    return run_dir, record


def ingest_findings(root: Path, path: Path, reviewer: str = "claude", run_id: str | None = None) -> dict:
    root = Path(root)
    run_dir, record = _load_run(root, run_id)
    data = read_json(Path(path), None)
    if isinstance(data, dict) and isinstance(data.get("result"), str):
        data = extract_json(data["result"])
    family = "anthropic" if reviewer in panel.ALL_CRITICS else reviewer
    findings = normalize_findings(data, reviewer, family)
    record["raw_findings"] = [f for f in record.get("raw_findings", []) if f.get("reviewer") != reviewer] + findings
    record.setdefault("reviewers", {})[reviewer] = {"family": family, "ok": True, "error": None, "status": "ran",
                                                    "ingested_from": str(path)}
    record["reviewers_run"] = sorted(set(record.get("reviewers_run", [])) | {reviewer})
    for key in ("reviewers_failed", "reviewers_not_run"):
        record[key] = [n for n in record.get(key, []) if n != reviewer]
    _reweigh(record)
    _save_run(root, run_dir, record)
    append_metric(root, "review", run_id=record["run_id"], action="ingest", reviewer=reviewer, promoted=len(record["promoted"]),
                  advisory=len(record["advisory"]), reviewers_run=record["reviewers_run"], reviewers_failed=record["reviewers_failed"])
    return {"ok": not record["promoted"], "run_id": record["run_id"], "promoted": record["promoted"], "advisory": record["advisory"],
            "collapsed": record["collapsed"], "findings_path": str(run_dir / "findings.json"), "reviewers_run": record["reviewers_run"],
            "reviewers_failed": record["reviewers_failed"], "summary": _summary(record, record["reviewers_run"], record["reviewers_failed"]),
            "table": format_findings_table(record["promoted"], record["advisory"])}


def reproduce_finding(root: Path, finding_id: str, run_id: str | None = None, timeout_s: int = 300) -> dict:
    root = Path(root)
    run_dir, record = _load_run(root, run_id)
    finding = next((f for f in record.get("raw_findings", []) if f.get("id") == finding_id or f.get("id", "").endswith(":" + finding_id)), None)
    if finding is None:
        raise CliError(f"finding {finding_id!r} not found in run {record.get('run_id')}")
    rr = execute_reproduction(root, finding, load_config(root), timeout_s)
    finding["reproduced"], finding["reproduction_result"] = rr["reproduced"], {k: rr[k] for k in ("summary", "refused", "reason", "exit_code")}
    (run_dir / "reproductions").mkdir(exist_ok=True)
    atomic_write(run_dir / "reproductions" / f"{re.sub(r'[^A-Za-z0-9_.-]', '_', finding['id'])}.json", json.dumps(rr, indent=1, default=str))
    _reweigh(record)
    _save_run(root, run_dir, record)
    append_metric(root, "reproduce", finding_id=finding["id"], reviewer=finding.get("reviewer"), reproduced=rr["reproduced"],
                  refused=rr["refused"], run_id=record["run_id"], auto=False)
    log_event(root, "reproduce", finding_id=finding["id"], reproduced=rr["reproduced"], refused=rr["refused"])
    promoted_now = any(finding["id"] in e.get("members", []) for e in record["promoted"])
    return {"ok": True, "finding_id": finding["id"], "reproduced": rr["reproduced"], "refused": rr["refused"], "summary": rr["summary"],
            "reason": rr["reason"], "command": rr["command"], "exit_code": rr["exit_code"], "promoted_now": promoted_now,
            "stdout_tail": rr["stdout_tail"], "stderr_tail": rr["stderr_tail"], "findings_path": str(run_dir / "findings.json")}


def register(subparsers: Any, common: Any = None) -> None:
    from lib import review_cli
    review_cli.register(subparsers, common)
