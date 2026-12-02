from __future__ import annotations

from pathlib import Path
from typing import Any

from lib.core import CliError, is_initialized, output, project_root
from lib.drill import evals_dir_default, format_drill_table, record_results, run_drills
from lib.report import compute_report, critic_scorecard, format_critic_table, format_table
from lib.review import ingest_findings, reproduce_finding, run_review
from lib.review_critics import ALL_CRITICS
from lib.review_gen_tests import dry_run_lines, gen_tests

def _root(args: Any) -> Path:
    root = project_root(getattr(args, "project", None))
    if not is_initialized(root):
        raise CliError(f"{root} is not an errorlimit project; run `errorlimit init` there first.")
    return root


def cmd_review(args: Any) -> int:
    root = _root(args)
    which = (["claude"] if getattr(args, "claude", False) else []) + list(getattr(args, "critic", None) or [])
    which = which or None
    if args.ingest:
        res = ingest_findings(root, Path(args.ingest), args.reviewer, args.run)
    else:
        res = run_review(root, which, force=args.force, auto_reproduce=not args.no_reproduce, packet_only=args.packet_only)
    lines = [f"review {res.get('run_id') or ''}: {res.get('summary')}"]
    if res.get("table"):
        lines += [res["table"], "Promoted = reproduced or confirmed by a second family; the author reproduces before changing anything.",
                  "Next: errorlimit reproduce <finding-id>   (details in " + str(res.get("findings_path")) + ")"]
    for key in ("spawn_instruction",):
        if res.get(key):
            lines.append(res[key])
    for name, err in (res.get("reviewer_errors") or {}).items():
        lines.append(f"{name}: {err}")
    output(args, res, "\n".join(lines))
    return 0 if (res.get("reviewers_run") or res.get("capped") or args.packet_only or args.ingest) else 1


def cmd_reproduce(args: Any) -> int:
    res = reproduce_finding(_root(args), args.finding_id, args.run, args.timeout)
    word = {True: "REPRODUCED", False: "did not reproduce", None: "not executed"}[res["reproduced"]]
    output(args, res, f"{res['finding_id']}: {word}. {res['summary']}" + (f"\n{res['stderr_tail'][-800:]}" if res["reproduced"] else "")
           + ("\nThis finding is now promoted; reproduce it yourself in the working tree before changing code." if res["promoted_now"] else ""))
    return 0


def cmd_gen_tests(args: Any) -> int:
    res = gen_tests(_root(args), Path(args.brief) if args.brief else None, Path(args.from_response) if args.from_response else None, args.timeout,
                    args.example)
    lines = []
    for c in res.get("checks", []):
        lines.append(("hidden test (code not shown)" if c["hidden"] else c["path"]) + ": " + c["checks"])
    lines += dry_run_lines(res)
    if res.get("command"):
        lines += ["Nested claude -p is not available here. Run this in a second terminal:", res["command"], res.get("next", "")]
    if res.get("error"):
        lines.append("error: " + str(res["error"]))
    output(args, res, "\n".join(lines) or "no tests written")
    return 0 if res.get("ok") else 1


def cmd_judge(args: Any) -> int:
    from lib.judge import judge
    res = judge(_root(args))
    output(args, res, "\n".join(res["lines"]))
    return 0


def cmd_drill(args: Any) -> int:
    root = project_root(getattr(args, "project", None))
    reviewers = [r.strip() for r in args.reviewers.split(",") if r.strip()] if args.reviewers else None
    res = run_drills(Path(args.evals) if args.evals else None, sample=args.sample, ids=args.drill, inject_n=args.inject, seed=args.seed,
                     reviewers=reviewers, do_review=not args.no_review, keep=args.keep)
    if res["records"]:
        res["recorded_to"] = record_results(res["records"], root, Path(res["evals_dir"]))
    text = format_drill_table(res["records"]) + (f"\nrecorded to {res.get('recorded_to')}" if res.get("recorded_to") else "")
    if any(r.get("review") for r in res["records"]):
        text += "\n\nper critic\n" + format_critic_table(critic_scorecard([r["review"] for r in res["records"] if r.get("review")],
                                                                          [], res["records"]))
    output(args, res, text if res["records"] else f"error: {res.get('error')}")
    return 0 if res["ok"] else 1


def cmd_report(args: Any) -> int:
    root = project_root(getattr(args, "project", None))
    res = compute_report(root, Path(args.evals) if args.evals else evals_dir_default())
    output(args, res, format_table(res["rows"]) + "\n\nper critic\n"
           + format_critic_table(res["critics"]) + f"\nsources: {res['sources']}")
    return 0


def register(subparsers: Any, common: Any = None) -> None:
    def add(name: str, help_text: str, func: Any) -> Any:
        parser = subparsers.add_parser(name, help=help_text, description=help_text)
        if callable(common):
            common(parser)
        else:
            parser.add_argument("--project", default=None)
            parser.add_argument("--json", action="store_true")
        parser.set_defaults(func=func)
        return parser

    p = add("review", "build the review packet, run the reviewers, weigh and store findings", cmd_review)
    p.add_argument("--claude", action="store_true", help="run the claude reviewer")
    p.add_argument("--critic", action="append", default=None, choices=ALL_CRITICS,
                   help="run this panel critic (repeatable); default: the enabled critics of config review.*")
    p.add_argument("--packet-only", dest="packet_only", action="store_true", help="write the packet and the spawn instruction only")
    p.add_argument("--force", action="store_true", help="run even when the two-round cap for this brief is reached")
    p.add_argument("--no-reproduce", dest="no_reproduce", action="store_true", help="do not execute reproductions automatically")
    p.add_argument("--ingest", metavar="FILE", help="add a findings JSON file written by a spawned reviewer subagent")
    p.add_argument("--reviewer", default="claude", help="reviewer name for --ingest")
    p.add_argument("--run", default=None, help="review run id (default: latest)")
    p = add("reproduce", "execute one finding's reproduction in a scratch copy and record the outcome", cmd_reproduce)
    p.add_argument("finding_id")
    p.add_argument("--run", default=None)
    p.add_argument("--timeout", type=int, default=300)
    p = add("gen-tests", "run the test-writer agent on the acceptance examples and promote the tests", cmd_gen_tests)
    p.add_argument("--brief", default=None)
    p.add_argument("--from-response", dest="from_response", default=None, help="ingest a saved second-terminal response")
    p.add_argument("--timeout", type=int, default=2700, help="seconds one run of the test writer may take")
    p.add_argument("--example", action="append", default=None, help="write tests for this acceptance example only (repeatable)")
    add("judge", "have an independent checker judge the failing tests the test writer wrote (after a failing verify)", cmd_judge)
    p = add("drill", "plant known bugs in a copy of a sample project and record which stage catches each", cmd_drill)
    p.add_argument("--inject", type=int, default=2, help="how many drills to run (random sample)")
    p.add_argument("--drill", action="append", default=None, help="drill id (repeatable)")
    p.add_argument("--sample", default=None, help="sample project name (pycalc, csvstats)")
    p.add_argument("--evals", default=None, help="evals directory (default: the plugin's evals folder)")
    p.add_argument("--reviewers", default=None, help="comma-separated reviewers for the review stage")
    p.add_argument("--no-review", dest="no_review", action="store_true", help="deterministic stages only")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--keep", action="store_true", help="keep the temporary copies for inspection")
    p = add("report", "compute the measurement table from ledger.jsonl and metrics.jsonl", cmd_report)
    p.add_argument("--evals", default=None)
