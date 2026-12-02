from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

from lib import test_parsers as tp
from lib.approved_commands import unapproved
from lib.core import LOG_FILE, STATE_DIR, STATE_FILE, git, load_features, load_state, save_state
from lib.drill import IGNORE_NAMES, copy_project, test_runner_command
from lib.housekeeping import remove_tree
from lib.report import load_jsonl
from lib.shell import run_command

_REASON = re.compile(r"^(?:FAILED|ERROR) (\S+) - (.+)$", re.M)
_E_LINE = re.compile(r"^E\s+(\S.*)$", re.M)
_VITEST_REASON = re.compile(r"^ ?FAIL\s+(.+?)\r?\n(\S[^\r\n]*)", re.M)
REASON_MAX = 300
SLOW_S = 10.0
SCREEN_SLOW_S = 60.0
ONE_FILE = "errorlimit cannot run one test file by itself with this project's test runner"
HELPER_NOTE = ("Who made this change: errorlimit's test writer, not the builder. The test writer may change a test helper "
               "(a file under tests/ that holds no test); the brief's rules about tests and errorlimit's guard on tests/ bind "
               "the builder only, so a changed helper is not a finding by itself. Report a helper change when it makes the "
               "helper accept output that an acceptance example says must fail, or check less than before (for example, it "
               "stops looking at part of the output). A helper that now reads the output closer to how a person sees it (for "
               "example, it loads the page's stylesheets) is a fix.")
_REPORT_ARGS = {"pytest": lambda p: ["--junitxml", str(p)],
                "vitest": lambda p: ["--reporter=default", "--reporter=json", f"--outputFile.json={p}"]}


def _seconds(runner: str, report: Path) -> dict:
    took: dict = {}
    try:
        if runner == "pytest":
            cases = [(c.get("name", "").split("[")[0], float(c.get("time") or 0)) for c in ET.parse(report).iter("testcase")]
        else:
            cases = [(a.get("title", ""), (a.get("duration") or 0) / 1000)
                     for r in json.loads(report.read_text(encoding="utf-8")).get("testResults", []) for a in r.get("assertionResults", [])]
    except (OSError, ValueError, ET.ParseError):
        return took
    for name, s in cases:
        took[name] = max(s, took.get(name, 0.0))
    return took


def unbuilt_examples(root: Path, state: dict) -> set:
    verified = False
    for rec in load_jsonl(Path(root) / STATE_DIR / LOG_FILE):
        if rec.get("kind") == "brief" and rec.get("action") == "begin":
            verified = False
        elif rec.get("kind") == "verify":
            verified = True
    if verified or not state.get("brief_id"):
        return set()
    return {a.get("id") for f in load_features(root)["features"] if isinstance(f, dict) and f.get("brief_id") == state["brief_id"]
            for a in f.get("acceptance") or [] if isinstance(a, dict)}


def _scratch(root: Path, tmp: Path) -> Path:
    listed = git(root, "ls-files", "-co", "--exclude-standard", "-z")
    files = None
    if listed.returncode == 0:
        files = [f for f in listed.stdout.split("\0") if f and not IGNORE_NAMES & set(Path(f).parts) and (root / f).is_file()]
        files += [".claude/launch.json"] * ((root / ".claude" / "launch.json").is_file() and ".claude/launch.json" not in files)
    return copy_project(root, tmp, include_hidden=True, files=files)


def _run_file(box: Path, tmp: Path, cfg: dict, n: int, dest: str, run: list, env: dict, timed: bool = True) -> tuple[list, int, str]:
    timeout = float(cfg.get("verify_timeout_s") or 600)
    argv, runner = test_runner_command(cfg, dest)
    if argv is None:
        return [], 0, ONE_FILE
    report = tmp / f"times-{n}.{'xml' if runner == 'pytest' else 'json'}"
    res = run_command(shlex.join(argv[:-1] + _REPORT_ARGS.get(runner, lambda p: [])(report) + argv[-1:]), box, timeout, env)
    parsed = tp.parse_test_output(runner, res["stdout"], res["stderr"], 124 if res["exit_code"] is None else res["exit_code"])
    if res.get("not_run") or res["exit_code"] in (126, 127):
        return [], 0, f"the test runner did not start (exit {res['exit_code']}: {(res['stderr'].strip().splitlines() or [''])[-1][:200]})"
    if parsed["unparsed"] and not res["timed_out"]:
        return [], 0, f"the test runner's output could not be read (exit {res['exit_code']})"
    text = (res["stdout"] + "\n" + res["stderr"]).replace(str(box), "<project>").replace(box.as_posix(), "<project>")
    failed = [t for t in run if tp.test_failed(parsed["failing_tests"], dest, t["name"])]
    if not failed and (res["timed_out"] or parsed["failed"] or parsed["errors"] or not parsed["collected"]):
        failed = run
    vitest = _VITEST_REASON.findall(text) if runner == "vitest" else []
    reasons = _REASON.findall(text) + vitest
    last = (_E_LINE.findall(text) or ["no test of this file ran"])[-1] if runner == "pytest" else (vitest or [("", "")])[0][1]
    last = f"timed out after {timeout:g}s" if res["timed_out"] else last
    took = _seconds(runner, report) if runner in _REPORT_ARGS else {}
    looks = "ERRORLIMIT_SCREEN" in (box / dest).read_text(encoding="utf-8-sig", errors="replace")
    limit = SCREEN_SLOW_S if looks else SLOW_S
    slow = [t for t in run if timed and t not in failed and took.get(t["name"], 0) > limit]
    return [{"path": dest, "test": t["name"], "hidden": dest.startswith("tests/hidden/"), "ids": sorted(t["ids"]),
             "reason": (next((why for entry, why in reasons if tp.test_failed([entry], dest, t["name"])), last)[:REASON_MAX]
                        if t in failed else f"too slow: took {took[t['name']]:.0f} s, more than {limit:g} s; "
                                            + ("look at the screen fewer times" if looks else "wait with fake timers or "
                                               "for the event itself, never for real time"))}
            for t in failed + slow], int(not took), ""


def _names_file(entry: str, dest: str) -> bool:
    path = entry.strip().replace("\\", "/").split("::")[0].split(" > ")[0].strip()
    return path == dest or path.endswith("/" + dest) or dest.endswith("/" + path)


def _run_existing(box: Path, tmp: Path, cfg: dict, n: int, runs: list, env: dict) -> tuple[list, str]:
    argv, runner = test_runner_command(cfg, runs[0][1])
    if argv is None:
        return [], ONE_FILE
    res = run_command(shlex.join(argv[:-1] + [dest for _, dest, _ in runs]), box, float(cfg.get("verify_timeout_s") or 600), env)
    parsed = tp.parse_test_output(runner, res["stdout"], res["stderr"], 124 if res["exit_code"] is None else res["exit_code"])
    readable = not (res["timed_out"] or parsed["unparsed"] or parsed["errors"]) and parsed["collected"] >= sum(len(r) for _, _, r in runs)
    if readable and res["exit_code"] == 0 and not parsed["failed"]:
        return [], ""
    named = [t for t in runs if any(_names_file(e, t[1]) for e in parsed["failing_tests"])] if readable else []
    failures: list = []
    for i, (_, dest, run) in enumerate(named or runs, n):
        got, _, note = _run_file(box, tmp, cfg, i, dest, run, env, False)
        if note:
            return [], note
        failures += got
    return failures, ""


def dry_run(root: Path, cfg: dict, staged: Path, skip_ids: set) -> dict:
    root, out = Path(root), {"tests": 0, "unbuilt": 0, "failures": [], "note": "", "untimed": 0, "already": [], "shared": []}
    todo, beside = [], []
    for f in sorted(p for p in Path(staged).rglob("*") if p.is_file()):
        dest = "tests/" + f.relative_to(staged).as_posix()
        tests = tp.scan_test_file(f)
        run = [t for t in tests if not (t["ids"] and t["ids"] <= skip_ids)]
        out["unbuilt"] += len(tests) - len(run)
        swap = not tests and not dest.startswith("tests/hidden/")
        if (root / dest).exists() and not (swap and not tp.scan_test_file(root / dest)):
            continue
        out["shared"] += [dest] * (swap and ((root / dest).exists() or f.name == "conftest.py"))
        if run:
            todo.append((f, dest, run))
        else:
            beside.append((f, dest))
    if not todo and not out["shared"]:
        return out
    if "test_command" in unapproved(root, cfg):
        out["note"] = "the test command was changed to one errorlimit does not run"
        return out
    tmp = Path(tempfile.mkdtemp(prefix="errorlimit-dryrun-"))
    try:
        box = _scratch(root, tmp)
        mine = [(f, dest) for f, dest, _ in todo] + beside
        for f, dest in mine:
            (box / dest).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(f, box / dest)
        for p in tp.find_test_files(box / "tests") if out["shared"] else []:
            dest, tests = p.relative_to(box).as_posix(), tp.scan_test_file(p)
            run = [t for t in tests if not (t["ids"] and t["ids"] <= skip_ids)]
            if dest not in {d for _, d in mine}:
                out["unbuilt"] += len(tests) - len(run)
                todo += [(None, dest, run)] * bool(run)
        env = {**os.environ, "PYTHONPATH": str(box) + os.pathsep + os.environ.get("PYTHONPATH", ""),
               "PYTHONDONTWRITEBYTECODE": "1", "COLUMNS": "400"}
        for n, (f, dest, run) in enumerate(t for t in todo if t[0] is not None):
            failures, untimed, out["note"] = _run_file(box, tmp, cfg, n, dest, run, env)
            if out["note"]:
                break
            out["tests"] += len(run)
            out["untimed"] += untimed
            out["failures"] += [{**x, "existing": False} for x in failures]
        old_runs = [t for t in todo if t[0] is None]
        if old_runs and not out["note"]:
            failures, out["note"] = _run_existing(box, tmp, cfg, len(todo), old_runs, env)
            out["tests"] += sum(len(run) for _, _, run in old_runs)
            out["failures"] += [{**x, "existing": True} for x in failures]
        old = {x["path"] for x in out["failures"] if x["existing"]}
        if old and not out["note"]:
            for f, dest in mine:
                if (root / dest).is_file():
                    shutil.copyfile(root / dest, box / dest)
                else:
                    (box / dest).unlink()
            before: set = set()
            for n, (f, dest, run) in enumerate([t for t in todo if t[1] in old], len(todo)):
                failures, _, out["note"] = _run_file(box, tmp, cfg, n, dest, run, env, False)
                before |= {(x["path"], x["test"]) for x in failures}
                if out["note"]:
                    break
            out["already"] = [x for x in out["failures"] if x["existing"] and (x["path"], x["test"]) in before]
            out["failures"] = [x for x in out["failures"] if x not in out["already"]]
    finally:
        out["cleanup"] = remove_tree(tmp)
    if out["note"]:
        out.update(tests=0, failures=[], already=[], broke=out["note"] != ONE_FILE)
    return out


def review_batch(root: Path, staged: Path, record: Path) -> dict:
    from lib.review import run_review
    root, staged = Path(root), Path(staged)
    batch = sorted("tests/" + f.relative_to(staged).as_posix() for f in staged.rglob("*") if f.is_file())
    check = {"ran": [], "proved": [], "notes": [], "error": "", "findings_path": str(record)}
    tmp = Path(tempfile.mkdtemp(prefix="errorlimit-helper-review-"))
    try:
        box = _scratch(root, tmp)
        for name in (STATE_FILE, "config.json", "last_verification.md"):
            if (root / STATE_DIR / name).is_file():
                (box / STATE_DIR).mkdir(exist_ok=True)
                shutil.copyfile(root / STATE_DIR / name, box / STATE_DIR / name)
        for verb, *args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "--no-gpg-sign", "--allow-empty", "-m", "before the batch")):
            done = git(box, "-c", "user.name=errorlimit", "-c", "user.email=errorlimit@localhost", verb, *args)
            if done.returncode != 0:
                check["error"] = f"git {verb} failed in the copy made for the reviewers: {done.stderr.strip()[:200]}"
                return check
        state = load_state(box)
        state["last_review_commit"] = git(box, "rev-parse", "HEAD").stdout.strip()
        save_state(box, state)
        for rel in batch:
            (box / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(staged / rel[len("tests/"):], box / rel)
        rev = run_review(box, force=True, note=HELPER_NOTE)
        if Path(rev.get("findings_path") or "").is_file():
            shutil.copyfile(rev["findings_path"], record)
        check["ran"] = rev["reviewers_run"]
        errors = "; ".join(f"{n}: {e}" for n, e in (rev.get("reviewer_errors") or {}).items())
        check["error"] = "" if check["ran"] else errors or ("no critic is enabled in config review.*" if not rev["which"] else rev["summary"])
        for f in rev["promoted"] + rev["advisory"]:
            loc = str(f.get("location") or "")
            item = {"location": loc or "no location", "claim": " ".join(str(f.get("claim") or "").split())[:REASON_MAX],
                    "proved": bool(f.get("promoted"))}
            path = re.split(r":L?\d|[#(\s]", loc.replace("\\", "/").removeprefix(box.as_posix() + "/").lstrip("./"), maxsplit=1)[0]
            on_batch = any(path == b or path.endswith("/" + b) for b in batch)
            (check["proved"] if item["proved"] and on_batch else check["notes"]).append(item)
    finally:
        check["cleanup"] = remove_tree(tmp)
    return check
