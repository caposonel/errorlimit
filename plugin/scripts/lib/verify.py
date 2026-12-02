from __future__ import annotations

import argparse
import hashlib
import json
import re
import secrets
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath

from lib import core, mutate as mut
from lib import recompute as rc
from lib import rerun_alone
from lib import test_parsers as tp
from lib.approved_commands import refusals, unapproved
from lib.registry import registry_check  # noqa: F401  (public API re-export)
from lib.report import load_jsonl
from lib.retire import _examples, untested
from lib.commands import owner_observation_line
from lib.shell import run_command
from lib.verify_hidden import describe as describe_hidden

parse_test_output = tp.parse_test_output

DEFAULTS = {"test_command": "python3 -m pytest -q tests", "hidden_test_command": "python3 -m pytest -q tests/hidden",
            "typecheck_command": None, "lint_command": None, "min_tests": 1,
            "verify_timeout_s": 600, "test_paths": ["tests"], "hidden_test_paths": ["tests/hidden"]}
_TAIL = 4000
_NONE_FOUND = " (none found: check the test command and paths)"
_ZERO = "visible tests: zero tests collected" + _NONE_FOUND
JUDGE = ("a failing test was written by errorlimit's test writer from an approved example: before asking the owner about "
         "it, run `errorlimit judge`; an independent checker runs it again on its own and says whether the test, the "
         "code or the example is wrong")


class VerifyError(Exception):
    pass



def _write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    core.atomic_write(path, json.dumps(obj, indent=2) + "\n")


def _config(root: Path) -> dict:
    cfg = dict(DEFAULTS)
    try:
        loaded = core.load_config(root) or {}
    except Exception:
        loaded = core.read_json(root / ".errorlimit" / "config.json", {})
    cfg.update(loaded)
    return cfg


def _new_run_id() -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()) + "-" + secrets.token_hex(3)


def _run(command: str, root: Path, timeout: float) -> dict:
    res = run_command(command, root, timeout)
    res["duration_s"] = res.pop("elapsed_s")
    if res["timed_out"]:
        res["exit_code"] = 124
    return {"command": command, **res}


def _first_line(text: str) -> str:
    return next((line.strip()[:160] for line in text.splitlines() if line.strip()), "")



def _evaluate_tests(kind: str, run, cfg: dict, empty_ok: bool = False, slow: tuple = ()):
    if run is None:
        return {"ran": False}, []
    parsed = tp.parse_test_output(tp.detect_runner(run["command"]), run["stdout"], run["stderr"], run["exit_code"])
    slow = tuple(s for s in slow if s in parsed["failing_tests"])
    parsed.update(failing_tests=[n for n in parsed["failing_tests"] if n not in slow], failed=parsed["failed"] - len(slow),
                  passed=parsed["passed"] + len(slow))
    counts = {"ran": True, **{k: parsed[k] for k in ("passed", "failed", "errors", "skipped", "collected", "ok",
                                                    "failing_tests", "unparsed", "runner")},
              "exit_code": run["exit_code"], "duration_s": run["duration_s"]}
    label = f"{kind} tests"
    min_tests = int(cfg.get("min_tests") or 1) if kind == "visible" else 1
    if run.get("not_run"):
        return counts, [f"{label}: not run ({_first_line(run['stderr'])})"]
    if run["timed_out"]:
        return counts, [f"{label}: timed out after {cfg.get('verify_timeout_s')}s"]
    if parsed["unparsed"]:
        return counts, [f"{label}: could not parse runner output (runner {parsed['runner']}, exit {run['exit_code']});"
                        " use a supported runner and at most one -q"]
    if parsed["collected"] == 0 and empty_ok and not parsed["errors"]:
        return counts, []
    if parsed["collected"] == 0:
        return counts, [f"{label}: zero tests collected{'' if parsed['errors'] else _NONE_FOUND}"]
    if parsed["failed"] or parsed["errors"]:
        names = parsed["failing_tests"]
        shown = ", ".join(names[:3]) or "names not parsed"
        more = f" (+{len(names) - 3} more)" if len(names) > 3 else ""
        return counts, [f"{label}: {parsed['failed']} failed, {parsed['errors']} errors: {shown}{more}"]
    if parsed["collected"] < min_tests:
        return counts, [f"{label}: {parsed['collected']} collected, below min_tests {min_tests}"]
    if parsed["passed"] == 0:
        return counts, [f"{label}: no test passed ({parsed['skipped']} skipped)"]
    if run["exit_code"] != 0 and not slow:
        return counts, [f"{label}: exit code {run['exit_code']} with no parsed failure"]
    return counts, []


def no_tests_yet(root: Path, failures: list) -> bool:
    if failures != [_ZERO] or core.features_counts(root)[1]:
        return False
    from lib.init_detect import detect_tests
    past = core.git(root, "log", "--all", "--diff-filter=A", "--name-only", "--format=", "-z")
    now = core.git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if past.returncode or now.returncode or not detect_tests(root)["no_tests"]:
        return False
    state_dir = root / core.STATE_DIR
    names = (past.stdout + "\0" + now.stdout).split("\0") + [str(r.get("path")) for r in load_jsonl(state_dir / "promotions.jsonl")]
    return not (any(tp.is_test_name(PurePosixPath(n.strip()).parts) for n in names if n.strip())
                or any(m.get("kind") == "verify" and m.get("visible_collected") for m in load_jsonl(state_dir / core.METRICS_FILE)))


def _evaluate_tool(kind: str, run):
    if run is None:
        return {"ran": False}, []
    ok = run["exit_code"] == 0 and not run["timed_out"]
    counts = {"ran": True, "exit_code": run["exit_code"], "ok": ok, "duration_s": run["duration_s"]}
    if ok:
        return counts, []
    first = _first_line(run["stderr"] + "\n" + run["stdout"])
    return counts, [f"{kind}: exit {run['exit_code']}" + (f" ({first})" if first else "")]


def _count_phrase(kind: str, c: dict) -> str:
    if not c.get("ran"):
        return f"{kind} not configured"
    if "collected" not in c:
        return f"{kind} exit {c['exit_code']}"
    if c.get("unparsed"):
        return f"{kind} unparsed (exit {c['exit_code']})"
    s = f"{kind} {c['passed']}/{c['collected']} passed"
    if c["failed"]:
        s += f", {c['failed']} failed"
    if c["errors"]:
        s += f", {c['errors']} errors"
    return s



def _update_features(root: Path, acc: dict, run_id: str, command: str, exit_code: int, summary: str, write: bool) -> dict:
    path = root / "features.json"
    data = core.read_json(path, None)
    report = {"total": 0, "passed": [], "unverified": {}}
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        return report
    before = json.dumps(data, sort_keys=True)
    now = core.now_iso()
    for feat in data["features"]:
        if not isinstance(feat, dict):
            continue
        fid = str(feat.get("id") or "?")
        ids = [a.get("id") for a in feat.get("acceptance") or [] if isinstance(a, dict) and a.get("id")]
        report["total"] += 1
        missing = [aid for aid in ids if not (acc.get(aid) or {}).get("passed")]
        if ids and not missing:
            evidence = {"run_id": run_id, "command": command, "exit_code": exit_code, "summary": summary,
                        "tests": sorted({t for aid in ids for t in acc[aid]["visible"]}),
                        "hidden_tests": len({t for aid in ids for t in acc[aid]["hidden"]})}
            feat.update({"passes": True, "evidence": evidence, "verified_by": "errorlimit verify", "verified_at": now})
            report["passed"].append(fid)
        else:
            report["unverified"][fid] = missing or ["no acceptance ids"]
            feat.update({"passes": False, "evidence": None, "verified_by": None, "verified_at": None})
    if write and json.dumps(data, sort_keys=True) != before:
        _write_json(path, data)
    return report


def _advance_phase(state: dict, ok: bool) -> str:
    phase = state.get("phase")
    if not ok:
        return "build" if phase in ("build", "verify", "accept") else phase
    return "accept" if phase in ("build", "verify") else phase


def _render_md(rec: dict, owner_line: str = "") -> str:
    lines = ["# Last verification", "", f"- Result: {'PASS' if rec['ok'] else 'FAIL'}",
             f"- Run: {rec['run_id']} at {rec['at']}"]
    for kind in ("visible", "hidden"):
        c = rec["counts"][kind]
        if c.get("ran"):
            lines.append(f"- {kind.title()} tests: {c['passed']} passed, {c['failed']} failed, {c['errors']} errors, "
                         f"{c['skipped']} skipped ({c['collected']} collected; exit {c['exit_code']}) via `{rec['commands'][kind]}`")
        else:
            lines.append(f"- {kind.title()} tests: UNVERIFIED (no command configured)")
    for kind in ("typecheck", "lint"):
        c = rec["counts"][kind]
        lines.append(f"- {kind.title()}: " + (f"exit {c['exit_code']} ({'ok' if c['ok'] else 'FAILED'})" if c.get("ran")
                                             else "UNVERIFIED (not configured)"))
    f = rec["features"]
    lines.append(f"- Features verified: {len(f['passed'])}/{f['total']}" + (f" ({', '.join(f['passed'])})" if f["passed"] else ""))
    if f["unverified"]:
        lines.append("- UNVERIFIED features: " + "; ".join(f"{k}: no passing test for {', '.join(v)}" for k, v in f["unverified"].items()))
    lines += [f"- {x}" for x in rerun_alone.lines(rec.get("slow") or [])]
    lines += [f"- Not checked: {x}" for x in rec.get("untested") or []]
    if rec["failures"]:
        lines += ["", "## Failures"] + [f"- {x}" for x in rec["failures"]]
    if owner_line:
        lines.append(owner_line)
    lines += ["", "Written by `errorlimit verify`. Anything not listed above is unverified."]
    return "\n".join(lines) + "\n"



def run_verify(root: Path, write: bool = True) -> dict:
    root = Path(root).resolve()
    if not (root / ".errorlimit" / "config.json").is_file():
        raise VerifyError(f"no .errorlimit/config.json under {root}; run `errorlimit init` first")
    from lib.review import work_tree
    cfg = _config(root)
    tree = work_tree(root) if write else None
    run_id = _new_run_id()
    timeout = float(cfg.get("verify_timeout_s") or 600)
    keys = (("visible", "test_command"), ("hidden", "hidden_test_command"), ("typecheck", "typecheck_command"), ("lint", "lint_command"))
    held = [k for k in unapproved(root, cfg) if k in {ck for _, ck in keys}]
    todo = {k: cfg[ck] for k, ck in keys if cfg.get(ck) and ck not in held}
    with ThreadPoolExecutor(max_workers=len(todo) if cfg.get("suites_together") and todo else 1) as pool:
        done = dict(zip(todo, pool.map(lambda command: _run(command, root, timeout), todo.values())))
    runs = {k: done.get(k) for k, _ in keys}
    retired = untested(root)
    counts, failures = {}, refusals(root, cfg, held)
    no_examples = core.features_counts(root)[1] == 0
    slow = {k: rerun_alone.passed_alone(root, cfg, runs[k], cfg[paths], cfg["hidden_test_paths"] * (k == "visible"))
            for k, paths in (("visible", "test_paths"), ("hidden", "hidden_test_paths"))}
    for kind in ("visible", "hidden"):
        counts[kind], fails = _evaluate_tests(kind, runs[kind], cfg, kind == "hidden" and no_examples,
                                              tuple(s["entry"] for s in slow[kind]))
        failures += fails
    for kind in ("typecheck", "lint"):
        counts[kind], fails = _evaluate_tool(kind, runs[kind])
        failures += fails
    ok = not failures
    tests_summary = "; ".join(_count_phrase(k, counts[k]) for k in ("visible", "hidden", "typecheck", "lint"))
    acc = tp.map_acceptance(root, {
        "visible": {"dirs": [root / p for p in cfg["test_paths"]], "exclude": [root / p for p in cfg["hidden_test_paths"]],
                    "result": counts["visible"] if counts["visible"].get("ran") else None},
        "hidden": {"dirs": [root / p for p in cfg["hidden_test_paths"]], "exclude": [],
                   "result": counts["hidden"] if counts["hidden"].get("ran") else None}})
    bare = sorted(a for a in _examples(core.load_features(root)) if a not in acc) if _ZERO in failures and not retired else []
    if bare:
        failures[failures.index(_ZERO)] = (f"{_ZERO[:-1]}; approved examples with no test yet: {', '.join(bare[:5])}; "
                                           "`errorlimit gen-tests` writes them)")
    command = cfg.get("test_command") or ""
    exit_code = runs["visible"]["exit_code"] if runs["visible"] else -1
    if runs["hidden"]:
        command = f"{command} && {cfg['hidden_test_command']}"
        exit_code = max(exit_code, runs["hidden"]["exit_code"])
    features = _update_features(root, acc, run_id, command, exit_code, tests_summary, write)
    outputs = {k: {"stdout_tail": r["stdout"][-_TAIL:], "stderr_tail": r["stderr"][-_TAIL:]} for k, r in runs.items() if r}
    failures += [JUDGE] * any(slot["failed"] for slot in acc.values())
    describe_hidden(counts, acc, failures, cfg["hidden_test_paths"], root)
    slow_list = [{"test": s["test"], "examples": s["examples"], "alone_s": s["alone_s"]} for s in slow["visible"]] + [
        {"hidden": True, "examples": s["examples"], "alone_s": s["alone_s"]} for s in slow["hidden"]]
    summary = f"{'PASS' if ok else 'FAIL'}: {tests_summary}; features {len(features['passed'])}/{features['total']}"
    if failures or retired:
        summary += " | " + " | ".join(failures[:1] + [f"not checked: {x}" for x in retired[:1]])
    record_path = root / ".errorlimit" / "verify" / f"{run_id}.json"
    record = {"schema": "errorlimit.verify/1", "run_id": run_id, "at": core.now_iso(), "ok": ok, "summary": summary,
              "commands": {k: cfg.get(ck) for k, ck in keys}, "counts": counts, "failures": failures, "untested": retired,
              "features": features, "acceptance": acc, "outputs": outputs, "slow": slow_list}
    state = core.load_state(root) or {}
    if write:
        _write_json(record_path, record)
        core.atomic_write(root / ".errorlimit" / "last_verification.md", _render_md(record, owner_observation_line(state)))
        state["last_verification"] = {"run_id": run_id, "ok": ok, "summary": summary, "at": record["at"],
                                      "record": record_path.relative_to(root).as_posix()}
        if ok and tree:
            state["checked_tree"] = tree
        phase = _advance_phase(state, ok and not retired)
        if phase != state.get("phase"):
            core.set_phase(root, state, phase, f"verify {'passed' if ok else 'failed'} ({run_id})")
        else:
            state["phase"] = phase
            core.save_state(root, state)
        core.log_event(root, "verify", run_id=run_id, ok=ok, summary=summary, failures=failures[:5])
        core.append_metric(root, "verify", run_id=run_id, ok=ok,
                           **{f"{k}_{m}": counts[k].get(m, 0) for k in ("visible", "hidden") for m in ("passed", "failed", "collected")},
                           features_passed=len(features["passed"]), features_total=features["total"])
    return {"ok": ok, "summary": summary, "counts": counts, "failures": failures, "untested": retired, "record_path": str(record_path), "slow": slow_list,
            "run_id": run_id, "phase": state.get("phase"), "no_tests_yet": no_tests_yet(root, failures),
            "features": features, "acceptance": acc}


_HIDDEN_HEADER = re.compile(r"^\s*(?:#|//|/\*|--)\s*hidden\s*:\s*true\b", re.I | re.M)
_HIDDEN_IMPORT = re.compile(r"^\s*(?:from|import)\s+tests\.hidden\b|^\s*from\s+\.hidden\b|tests/hidden|"
                            r"require\([^)]*hidden|from\s+['\"][^'\"]*hidden[^'\"]*['\"]", re.M)


def _reject_reason(text: str, hidden: bool, dest: Path, src: Path, writer: bool):
    if "\x00" in text:
        return "binary file"
    if not writer and any(t["ids"] for t in tp.scan_test_file(src)):
        return "carries an acceptance example id; a test that counts for an example comes only from `errorlimit gen-tests`"
    if not hidden and _HIDDEN_IMPORT.search(text):
        return "visible test imports or reads tests/hidden"
    if dest.exists() and not (writer and not hidden and not tp.scan_test_file(dest) and not tp.scan_test_file(src)):
        return "destination exists; promoted tests are never overwritten (ask the owner to edit tests)"
    looks_like_test = src.suffix in tp.TEST_FILE_SUFFIXES and (src.name.startswith("test") or "test" in src.name.lower())
    if looks_like_test and src.suffix == ".py" and not tp.scan_test_file(src):
        return "no test definitions found"


def promote_tests(root: Path, from_dir: Path, writer: bool = False) -> dict:
    root = Path(root).resolve()
    src = (root / from_dir).resolve()
    result = {"promoted": [], "hidden": [], "rejected": [], "replaced": []}
    if not src.is_dir():
        result["rejected"].append(f"{from_dir}: not a directory")
        return result
    hashes = {}
    for f in sorted(p for p in src.rglob("*") if p.is_file()):
        rel = f.relative_to(src)
        if f.name.startswith(".") or "__pycache__" in rel.parts or f.name.lower().startswith("readme"):
            continue
        text = f.read_text(encoding="utf-8-sig", errors="replace")
        hidden = "hidden" in rel.parts[:-1] or bool(_HIDDEN_HEADER.search("\n".join(text.splitlines()[:10])))
        inner = Path(*[p for p in rel.parts if p != "hidden"]) if hidden else rel
        dest = root / "tests" / ("hidden" if hidden else "") / inner
        reason = _reject_reason(text, hidden, dest, f, writer)
        if reason:
            result["rejected"].append(f"{rel.as_posix()}: {reason}")
            continue
        drel = dest.relative_to(root).as_posix()
        result["replaced"] += [drel] * dest.exists()
        dest.parent.mkdir(parents=True, exist_ok=True)
        core.atomic_write(dest, text)
        f.unlink()
        (result["hidden"] if hidden else result["promoted"]).append(drel)
        hashes[drel] = hashlib.sha256(dest.read_bytes()).hexdigest()
    if hashes:
        now = core.now_iso()
        state = core.load_state(root) or {}
        kept = [p for p in state.get("promoted_tests") or [] if isinstance(p, dict) and p.get("path") not in hashes]
        state["promoted_tests"] = kept + [{"path": p, "sha256": h, "at": now} for p, h in sorted(hashes.items())]
        history = list(state.get("promotions") or [])
        history.append({"at": now, "from": str(src), "files": sorted(hashes)})
        state["promotions"] = history[-20:]
        state["tests_promoted_at"] = now
        core.save_state(root, state)
        journal = root / ".errorlimit" / "promotions.jsonl"
        lines = "".join(json.dumps({"path": p, "sha256": h, "at": now, "from": str(src)}) + "\n" for p, h in sorted(hashes.items()))
        core.atomic_write(journal, (journal.read_text(encoding="utf-8-sig") if journal.exists() else "") + lines)
        core.log_event(root, "promote-tests", promoted=result["promoted"], hidden=result["hidden"], rejected=result["rejected"],
                       replaced=result["replaced"])
    return result



def _root(args) -> Path:
    project = getattr(args, "project", None)
    try:
        return Path(core.project_root(project)).resolve()
    except Exception:
        return Path(project or Path.cwd()).resolve()


def _emit(args, payload: dict, lines: list) -> None:
    print(json.dumps(payload, indent=2, default=str) if getattr(args, "json", False) else "\n".join(lines))


def cmd_verify(args) -> int:
    root = _root(args)
    try:
        res = run_verify(root, write=not getattr(args, "reproduce_only", False))
    except VerifyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    lines = [res["summary"]] + [f"  - {f}" for f in rerun_alone.lines(res["slow"]) + res["failures"]]
    lines.append(f"record: {res['record_path']}")
    _emit(args, res, lines)
    return 0 if res["ok"] else 1


def cmd_promote(args) -> int:
    if bool(args.undo) == bool(args.from_dir):
        print("error: promote-tests takes --from <staging directory>, or --undo <time|last> with --reason", file=sys.stderr)
        return 2
    if args.undo:
        from lib.retire import undo_promotion
        lines = undo_promotion(_root(args), args.undo, str(args.reason or "").strip())
        _emit(args, {"undone": args.undo, "files": lines}, lines)
        return 0 if any(not ln.startswith("left: ") for ln in lines) else 1
    res = promote_tests(_root(args), Path(args.from_dir))
    lines = [f"promoted: {', '.join(res['promoted']) or 'none'}", f"hidden: {', '.join(res['hidden']) or 'none'}"]
    lines += [f"rejected: {r}" for r in res["rejected"]]
    _emit(args, res, lines)
    return 1 if res["rejected"] else 0


def cmd_mutate(args) -> int:
    res = mut.mutate_quick(_root(args), files=args.files or None, max_mutants=args.max_mutants,
                           prefer_mutmut=not args.quick)
    core.append_metric(_root(args), "mutate", mutants=res["mutants"], killed=res["killed"], score=res["score"])
    _emit(args, res, mut.render(res))
    return 0 if res.get("baseline_ok") is not False and res["mutants"] else 1


def cmd_registry(args) -> int:
    res = registry_check(args.ecosystem, args.name, timeout=args.timeout)
    _emit(args, res, [f"{res['verdict']}: {res.get('name', args.name)} ({res.get('ecosystem', args.ecosystem)}) {res['reason']}"])
    return 0 if res["verdict"] == "known" else 1


def cmd_recompute(args) -> int:
    root = _root(args)
    cfg = _config(root) if (root / ".errorlimit" / "config.json").is_file() else {}
    section = cfg.get("recompute") or {}
    script = args.script or section.get("script")
    claims = args.claims or section.get("claims")
    if not script or not claims:
        print("error: --script and --claims are required (or config.recompute.script/claims)", file=sys.stderr)
        return 1
    tol = args.tolerance if args.tolerance is not None else float(section.get("tolerance", 1e-6))
    res = rc.run_recompute(root, script, claims, rel_tol=tol, lint_paths=args.lint or section.get("lint_paths"))
    _emit(args, res, rc.render(res))
    return 0 if res["ok"] else 1


def register(subparsers, common) -> None:
    parents = [] if common is None or callable(common) and not isinstance(common, argparse.ArgumentParser) else (
        list(common) if isinstance(common, (list, tuple)) else [common])

    def add(name: str, help_text: str, func) -> argparse.ArgumentParser:
        p = subparsers.add_parser(name, parents=parents, help=help_text)
        if callable(common) and not isinstance(common, argparse.ArgumentParser):
            common(p)
        p.set_defaults(func=func)
        return p

    p = add("verify", "run tests, hidden tests, typecheck, lint; update features.json", cmd_verify)
    p.add_argument("--reproduce-only", action="store_true", help="run the commands and report; write nothing")
    p = add("promote-tests", "move staged tests into tests/ or tests/hidden/", cmd_promote)
    p.add_argument("--from", dest="from_dir", help="staging directory")
    p.add_argument("--undo", metavar="TIME", help="take one promotion back out: its time in .errorlimit/promotions.jsonl, or `last`")
    p.add_argument("--reason", help="with --undo: why, logged")
    p = add("mutate", "flip operators one at a time and count killed mutants", cmd_mutate)
    p.add_argument("--quick", action="store_true", help="builtin flips on changed files (skip mutmut)")
    p.add_argument("--files", nargs="*", default=None, help="files to mutate (default: changed .py files)")
    p.add_argument("--max-mutants", type=int, default=12)
    p = add("registry-check", "look a package name up in its registry", cmd_registry)
    p.add_argument("ecosystem", help="pypi|npm|crates|go|rubygems (or pip, cargo, gem ...)")
    p.add_argument("name")
    p.add_argument("--timeout", type=float, default=8.0)
    p = add("recompute", "recompute claimed numbers and run the leakage lint", cmd_recompute)
    p.add_argument("--script", default=None)
    p.add_argument("--claims", default=None)
    p.add_argument("--tolerance", type=float, default=None, help="relative tolerance (default 1e-6)")
    p.add_argument("--lint", nargs="*", default=None, help="paths for the leakage lint (default: script directory)")
