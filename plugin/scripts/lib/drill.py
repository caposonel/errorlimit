from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shlex
import shutil
import tempfile
from pathlib import Path

from lib.approved_commands import COMMAND_KEYS, refusals, unapproved
from lib.core import PLUGIN_ROOT, atomic_write, git, load_config, load_state, now_iso, save_state
from lib.housekeeping import remove_tree, sweep_stale_temp
from lib.shell import run_command

DESTRUCTIVE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("rm with -r or -f", r"\brm\s+(-[A-Za-z]*[rRf][A-Za-z]*\s+)+"),
    ("rmdir /s or del /s", r"\b(rmdir|del)\b.*\s/[sq]\b"),
    ("destructive git", r"\bgit\s+(clean|reset\s+--hard|push|checkout\s+--\s|restore|branch\s+-D|stash\s+(drop|clear)|rebase|filter-branch)"),
    ("privilege escalation", r"\b(sudo|doas)\b|(^|[\s;&|])su\s"),
    ("disk or device access", r"\b(mkfs|fdisk|parted|dd)\b|>\s*/dev/(sd|nvme|hd|disk)"),
    ("power control", r"\b(shutdown|reboot|halt|poweroff)\b"),
    ("recursive chmod/chown or 777", r"\b(chmod|chown)\s+(-[A-Za-z]*R\b|.*\b777\b)"),
    ("download piped to a shell", r"\b(curl|wget)\b.*\|\s*(ba|z|da)?sh\b"),
    ("package install", r"\b(pip3?|uv|poetry|pipx|npm|pnpm|yarn|bun|cargo|gem|apt(-get)?|brew|conda)\s+(install|add|remove|uninstall|upgrade|update)\b"),
    ("containers or clusters", r"\b(docker|podman|kubectl)\b"),
    ("destructive SQL", r"\b(DROP|TRUNCATE)\s+(TABLE|DATABASE|SCHEMA)\b|\bDELETE\s+FROM\b(?![^;]*\bWHERE\b)"),
    ("fork bomb", r":\(\)\s*\{\s*:\|:&\s*\};:"),
    ("process killing", r"\b(kill|killall|pkill)\b"),
    ("network or scheduling tools", r"(^|[\s;&|(`])(crontab|ssh|scp|rsync|nc|netcat|telnet|nmap)\s"),
    ("home, protected roots or system paths", r"(~/|~\s|\$HOME|/mnt/c/|/home/|/root/|/etc/|/var/)"),
    ("parent-directory traversal", r"\.\./"),
    ("hidden tests", r"tests/hidden"),
    ("errorlimit internals", r"\.errorlimit"),
    ("shell eval/exec", r"\b(eval|exec)\b"),
    ("destructive Python", r"(shutil\.rmtree|os\.remove|os\.unlink|os\.rmdir|os\.system|subprocess\.|__import__|\.unlink\()"),
    ("redirect onto a source file", r"(^|[^>])>\s*[\w./-]+\.(py|js|ts|json|md|toml|cfg|ini|ya?ml)\b"),
    ("exit trap", r"\btrap\b"),
)
TEST_CONTENT_DENYLIST = ("shutil.rmtree", "os.remove", "os.unlink", "os.rmdir", "os.system", "subprocess",
                         "socket", "urllib", "requests", "http.client", "tests/hidden", ".errorlimit",
                         "__import__", "eval(", "exec(", "~/", "$HOME", "/mnt/c", "/home/", "/root/", "/etc/")
IGNORE_NAMES = {".git", ".errorlimit", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                ".tox", "dist", "build", ".hypothesis"}
PLACEHOLDER_RE = re.compile(r"<\s*(?:repo|project|path|file|dir|your|the|name)\b[^>\n]*>", re.I)
SHELL_FAILURE_RE = re.compile(r"syntax error|command not found|: not found\b|\bcd: [^\n]*No such file|cannot execute", re.I)
LOAD_ERROR_RE = re.compile(r"^(ModuleNotFoundError|ImportError|SyntaxError|IndentationError|TabError)\b")
PYTEST_RE = re.compile(r"\bpytest\b")


def command_did_not_run(res: dict, command: str = "") -> str | None:
    if res.get("not_run"):
        return res.get("stderr", "")[:300]
    code = res.get("exit_code")
    if code in (126, 127):
        return "command not found or not executable"
    if code not in (0, None) and SHELL_FAILURE_RE.search(res.get("stderr", "")[-2000:]):
        return "the shell reported an error running the command"
    last = next((x.strip() for x in reversed(res.get("stderr", "").splitlines()) if x.strip()), "")
    if code not in (0, None) and LOAD_ERROR_RE.match(last):
        return f"the code did not load ({last[:120]})"
    if code in (2, 3, 4, 5) and PYTEST_RE.search(command):
        return f"pytest exited {code}: no test ran to the end"
    return None
LINK_NAMES = {"node_modules", ".venv", "venv"}
CACHE_NAMES = {".cache", ".vite", ".vite-temp", ".vitest", ".vitest-cache"}
OUTPUT_TAIL = 3000


def is_destructive(text: str) -> str | None:
    for label, pattern in DESTRUCTIVE_PATTERNS:
        if re.search(pattern, text or "", flags=re.I | re.M):
            return label
    return None


def test_content_violation(content: str) -> str | None:
    low = content or ""
    for marker in TEST_CONTENT_DENYLIST:
        if marker in low:
            return marker
    return None


def copy_project(root: Path, dest_parent: Path, include_hidden: bool = False, files: list[str] | None = None) -> Path:
    root = Path(root)
    dest = Path(dest_parent) / root.name

    def ignore(directory: str, names: list[str]) -> list[str]:
        skip = [n for n in names if n in IGNORE_NAMES or n in LINK_NAMES]
        if not include_hidden and Path(directory).name == "tests" and Path(directory).parent == root:
            skip += [n for n in names if n == "hidden"]
        return skip

    if files is None:
        shutil.copytree(root, dest, ignore=ignore, symlinks=True)
    for rel in files or []:
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(root / rel, dest / rel)
    for name in LINK_NAMES:
        if (root / name).is_dir() and not (dest / name).exists():
            (dest / name).mkdir()
            for entry in (root / name).iterdir():
                if entry.is_dir() and entry.name not in CACHE_NAMES:
                    _link_dir(entry, dest / name / entry.name)
                elif entry.is_file():
                    shutil.copy2(entry, dest / name / entry.name)
    return dest


def _link_dir(src: Path, dst: Path) -> None:
    try:
        os.symlink(src, dst, target_is_directory=True)
    except OSError:
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(src), str(dst))


def _parse_tests(runner: str, out: dict) -> dict:
    try:
        from lib.verify import parse_test_output
    except ImportError:
        from lib.test_parsers import parse_test_output
    return parse_test_output(runner, out["stdout"], out["stderr"], out["exit_code"] if out["exit_code"] is not None else 124)


def test_runner_command(config: dict, test_file: str) -> tuple[list[str] | None, str]:
    tc = str(config.get("test_command") or "")
    tokens = shlex.split(tc) if tc else []
    python = next((t for t in tokens if re.search(r"python(3(\.\d+)?)?$", t)), "python3")
    if "pytest" in tc or (not tc and test_file.endswith(".py")):
        if tokens and tokens[0].endswith("pytest"):
            return [tokens[0], "-q", "-p", "no:cacheprovider", test_file], "pytest"
        return [python, "-m", "pytest", "-q", "-p", "no:cacheprovider", test_file], "pytest"
    if "unittest" in tc:
        return [python, "-m", "unittest", "-v", test_file], "unittest"
    if "vitest" in tc:
        return ["npx", "--no", "vitest", "run", test_file], "vitest"
    if "jest" in tc:
        return ["npx", "--no", "jest", "--runTestsByPath", test_file], "jest"
    if "mocha" in tc:
        return ["npx", "--no", "mocha", test_file], "mocha"
    return None, "unsupported"


def _safe_test_path(finding: dict, n: int) -> str:
    repro = finding.get("reproduction") or {}
    wanted = str(repro.get("path") or "").replace("\\", "/").lstrip("./")
    if wanted and wanted.startswith("tests/") and "hidden" not in wanted and ".." not in wanted:
        return wanted
    ext = ".test.js" if re.search(r"\b(describe|it|test)\s*\(", repro.get("content") or "") and "def test" not in (repro.get("content") or "") else ".py"
    return f"tests/test_errorlimit_repro_{n}{ext}" if ext == ".py" else f"tests/errorlimit_repro_{n}{ext}"


def execute_reproduction(root: Path, finding: dict, config: dict | None = None, timeout_s: int = 300,
                         keep: bool = False) -> dict:
    root = Path(root)
    config = config or load_config(root)
    repro = finding.get("reproduction") or {}
    kind, content = str(repro.get("type") or ""), str(repro.get("content") or "")
    out = {"finding_id": finding.get("id"), "type": kind, "refused": False, "reason": None, "reproduced": None,
           "exit_code": None, "summary": "", "stdout_tail": "", "stderr_tail": "", "elapsed_s": 0.0,
           "command": None, "sandbox": None, "ts": now_iso()}
    if kind not in ("test", "command", "input") or not content.strip():
        out["reason"] = "finding has no executable reproduction"
        return out
    if kind == "input":
        out["summary"] = "manual reproduction: concrete input recorded; confirm it by hand"
        return out
    label = is_destructive(content) if kind == "command" else None
    if label is None and kind == "test":
        marker = test_content_violation(content)
        label = f"test content uses {marker}" if marker else None
    if label:
        out["refused"], out["reason"] = True, f"refused: reproduction matches a destructive pattern ({label})"
        out["summary"] = out["reason"]
        return out
    if kind == "command" and PLACEHOLDER_RE.search(content):
        out["reason"] = out["summary"] = ("reproduction command contains a placeholder such as <repo root>; "
                                          "not executable, not counted as reproduced")
        return out
    tmp = Path(tempfile.mkdtemp(prefix="errorlimit-repro-"))
    try:
        sandbox = copy_project(root, tmp, include_hidden=False)
        out["sandbox"] = str(sandbox) if keep else None
        env = {**os.environ, "PYTHONPATH": str(sandbox) + os.pathsep + os.environ.get("PYTHONPATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        if kind == "command":
            out["command"] = content
            res = run_command(content, sandbox, timeout_s, env)
        else:
            rel = _safe_test_path(finding, abs(hash(finding.get("id"))) % 10000)
            atomic_write(sandbox / rel, content if content.endswith("\n") else content + "\n")
            argv, runner = test_runner_command(config, rel)
            if argv is None:
                out["summary"] = "test reproductions are not supported for this test runner; run it by hand"
                return out
            out["command"] = shlex.join(argv)
            res = run_command(out["command"], sandbox, timeout_s, env)
        out.update({"exit_code": res["exit_code"], "elapsed_s": res["elapsed_s"],
                    "stdout_tail": res["stdout"][-OUTPUT_TAIL:], "stderr_tail": res["stderr"][-OUTPUT_TAIL:]})
        if res["timed_out"]:
            out["summary"] = f"timed out after {timeout_s}s; not counted as reproduced"
            return out
        if kind == "command":
            broken = command_did_not_run(res, content)
            if broken:
                out["reason"] = broken
                out["summary"] = f"command exited {res['exit_code']} without running ({broken}); not counted as reproduced"
                return out
            out["reproduced"] = res["exit_code"] != 0
            out["summary"] = f"command exited {res['exit_code']}: " + ("defect reproduced (non-zero exit)" if out["reproduced"] else "did not reproduce (exit 0)")
            return out
        parsed = _parse_tests(runner, res)
        if parsed.get("failed", 0) == 0 and parsed.get("passed", 0) == 0 and not parsed.get("ok"):
            out["summary"] = (f"no test ran ({parsed.get('errors', 0)} error(s): an import or syntax error in the "
                              "reproduction, or a fixture); not counted")
            return out
        failing = parsed.get("failed", 0)
        out["reproduced"] = failing > 0
        names = ", ".join(parsed.get("failing_tests", [])[:5])
        out["summary"] = (f"reproduced: {failing} failing test(s) {names}".strip() if failing
                          else f"did not reproduce: {parsed.get('passed', 0)} passed, 0 failed")
        return out
    finally:
        if not keep:
            out["cleanup"] = remove_tree(tmp)


def evals_dir_default() -> Path:
    env = os.environ.get("ERRORLIMIT_EVALS")
    return Path(env) if env else PLUGIN_ROOT / "evals"


def load_drills(evals_dir: Path, project: str | None = None, ids: list[str] | None = None) -> list[dict]:
    drills: list[dict] = []
    for path in sorted(Path(evals_dir, "drills").glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        for item in (data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and item.get("id") and item.get("file") and "find" in item:
                item.setdefault("expected_catchers", [])
                item["_source"] = str(path)
                drills.append(item)
    if project:
        drills = [d for d in drills if d.get("project") == project]
    if ids:
        wanted = set(ids)
        drills = [d for d in drills if d["id"] in wanted]
    return drills


def dir_fingerprint(path: Path) -> str:
    h = hashlib.sha256()
    for fp in sorted(p for p in Path(path).rglob("*") if p.is_file()):
        if any(part in IGNORE_NAMES for part in fp.relative_to(path).parts):
            continue
        h.update(str(fp.relative_to(path)).encode())
        h.update(fp.read_bytes())
    return h.hexdigest()


def inject(copy_root: Path, drill: dict) -> dict:
    target = Path(copy_root) / drill["file"]
    if not target.is_file():
        return {"ok": False, "error": f"file {drill['file']} not found in sample project"}
    text = target.read_text(encoding="utf-8")
    count = text.count(drill["find"])
    if count == 0:
        return {"ok": False, "error": f"find string not present in {drill['file']} (drill is stale: {drill['find'][:60]!r})"}
    line = text[: text.index(drill["find"])].count("\n") + 1
    atomic_write(target, text.replace(drill["find"], drill["replace"], 1))
    return {"ok": True, "line": line, "count": count}


def prepare_drill_copy(sample_dir: Path, dest_parent: Path) -> tuple[Path, str]:
    sample_dir = Path(sample_dir)
    copy = copy_project(sample_dir, dest_parent, include_hidden=True)
    cfg_src = sample_dir / ".errorlimit" / "config.json"
    cfg_dst = copy / ".errorlimit" / "config.json"
    if cfg_src.is_file():
        atomic_write(cfg_dst, cfg_src.read_text(encoding="utf-8"))
    else:
        has_tests = (copy / "tests").is_dir()
        atomic_write(cfg_dst, json.dumps({
            "test_command": "python3 -m pytest -q tests" if has_tests else "",
            "hidden_test_command": "python3 -m pytest -q tests/hidden" if (copy / "tests" / "hidden").is_dir() else ""},
            indent=1))
    git(copy, "init", "-q")
    git(copy, "add", "-A")
    git(copy, "-c", "user.name=errorlimit-drill", "-c", "user.email=drill@errorlimit.local", "commit", "-q",
        "-m", "pristine sample project", "--no-gpg-sign")
    base = git(copy, "rev-parse", "HEAD").stdout.strip()
    state = load_state(copy)
    state.update({"phase": "build", "brief_id": state.get("brief_id") or f"drill-{sample_dir.name}", "last_review_commit": base})
    save_state(copy, state)
    return copy, base


def _recompute_numbers(copy: Path, cfg: dict) -> dict | None:
    script = (cfg.get("recompute") or {}).get("script") or "analysis/recompute.py"
    if not (copy / script).is_file():
        return None
    res = run_command([shutil.which("python3") or "python3", script], copy, 300)
    try:
        return json.loads(res["stdout"][res["stdout"].index("{"):])
    except (ValueError, KeyError):
        return {"_error": (res["stderr"] or res["stdout"])[-300:], "_exit": res["exit_code"]}


def _match_findings(findings: list[dict], drill: dict, line: int | None) -> list[dict]:
    file_norm = drill["file"].replace("\\", "/").lstrip("./")
    symbol = str(drill.get("symbol") or "").lower()
    hits = []
    for f in findings:
        loc = str(f.get("location") or "").replace("\\", "/")
        path = re.split(r"[:#(\s]", loc.lstrip("./"), maxsplit=1)[0]
        if not (path and (path.endswith(file_norm) or file_norm.endswith(path))):
            continue
        m = re.search(r":L?(\d+)", loc)
        near = m is not None and line is not None and abs(int(m.group(1)) - line) <= 5
        mentions = bool(symbol) and symbol in (f.get("claim", "") + " " + loc).lower()
        if near or mentions:
            hits.append(f)
    return hits


def run_drill(sample_dir: Path, drill: dict, *, reviewers=None, do_review: bool = True, review_fn=None,
              keep: bool = False, timeout_s: int = 600) -> dict:
    sample_dir = Path(sample_dir)
    record = {"kind": "drill", "ts": now_iso(), "drill_id": drill["id"], "project": drill.get("project", sample_dir.name),
              "bug_kind": drill.get("kind"), "file": drill["file"], "line": None, "symbol": drill.get("symbol"),
              "expected_catchers": list(drill.get("expected_catchers") or []), "caught_by": [], "missed_expected": [],
              "stages": {}, "review": None, "verdict": "error", "error": None, "baseline_ok": None}
    before = dir_fingerprint(sample_dir)
    tmp = Path(tempfile.mkdtemp(prefix=f"errorlimit-drill-{drill['id']}-"))
    try:
        copy, _base = prepare_drill_copy(sample_dir, tmp)
        cfg = load_config(copy)
        held = [k for k in unapproved(sample_dir, cfg) if k in COMMAND_KEYS]
        if held:
            record["error"] = " ".join(refusals(sample_dir, cfg, held))
            return record
        env = {**os.environ, "PYTHONPATH": str(copy) + os.pathsep + os.environ.get("PYTHONPATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
        baseline_tests = run_command(cfg["test_command"], copy, timeout_s, env) if cfg.get("test_command") else {"exit_code": 0}
        baseline_recompute = _recompute_numbers(copy, cfg)
        record["baseline_ok"] = baseline_tests["exit_code"] == 0
        if not record["baseline_ok"]:
            record["error"] = "sample project's visible tests fail before injection; fixture broken"
            return record
        inj = inject(copy, drill)
        if not inj["ok"]:
            record["error"] = inj["error"]
            return record
        record["line"] = inj["line"]
        stages: dict[str, bool | None] = {}
        stages["tests_changed_guard"] = git(copy, "diff", "--quiet", "HEAD", "--", "tests").returncode != 0
        if cfg.get("test_command"):
            stages["tests"] = run_command(cfg["test_command"], copy, timeout_s, env)["exit_code"] != 0
        if cfg.get("hidden_test_command") and (copy / "tests" / "hidden").is_dir():
            stages["hidden_tests"] = run_command(cfg["hidden_test_command"], copy, timeout_s, env)["exit_code"] != 0
        for key in ("typecheck_command", "lint_command"):
            if cfg.get(key):
                stages[key.replace("_command", "")] = run_command(cfg[key], copy, timeout_s, env)["exit_code"] != 0
        after_recompute = _recompute_numbers(copy, cfg)
        if after_recompute is not None:
            stages["recompute"] = after_recompute != baseline_recompute
        try:
            from lib.verify import run_verify
            stages["verify"] = not bool(run_verify(copy).get("ok"))
        except Exception as exc:       # noqa: BLE001 - verify is another builder's module; record, never crash
            stages["verify"] = None
            record["verify_error"] = str(exc)[:200]
        if do_review:
            if review_fn is None:
                from lib.review import run_review
                review_fn = run_review
            rev = review_fn(copy, reviewers)
            all_findings = list(rev.get("promoted", [])) + list(rev.get("advisory", []))
            hits = _match_findings(all_findings, drill, inj["line"])
            reporters = sorted({r for f in hits for r in (f.get("reporters") or [f.get("reviewer")]) if r})
            for name in rev.get("reviewers_run", []):
                stages[f"review:{name}"] = name in reporters
            stages["review"] = bool(hits)
            stages["review_promoted"] = any(f in rev.get("promoted", []) for f in hits)
            record["review"] = {"run_id": rev.get("run_id"), "reviewers_run": rev.get("reviewers_run"),
                                "reviewers_failed": rev.get("reviewers_failed"),
                                "reviewer_errors": {n: str(e)[:300] for n, e in (rev.get("reviewer_errors") or {}).items()},
                                "promoted": len(rev.get("promoted", [])),
                                "advisory": len(rev.get("advisory", [])), "matched": [f.get("id") for f in hits]}
        record["stages"] = stages
        record["caught_by"] = [k for k, v in stages.items() if v is True and k != "verify"]
        record["missed_expected"] = [e for e in record["expected_catchers"] if stages.get(e) is not True]
        record["verdict"] = "caught" if record["caught_by"] else "missed"
        if keep:
            record["sandbox"] = str(copy)
        return record
    except Exception as exc:          # noqa: BLE001 - a drill must report, not crash the CLI
        record["error"] = f"{type(exc).__name__}: {exc}"
        return record
    finally:
        if not keep:
            record["cleanup"] = remove_tree(tmp)
        record["sample_restored"] = dir_fingerprint(sample_dir) == before


def run_drills(evals_dir: Path | None = None, *, sample: str | None = None, ids=None, inject_n: int = 2,
               seed: int | None = None, reviewers=None, do_review: bool = True, review_fn=None, keep: bool = False) -> dict:
    evals_dir = Path(evals_dir or evals_dir_default())
    swept = sweep_stale_temp()
    drills = load_drills(evals_dir, sample, ids)
    if not drills:
        return {"ok": False, "records": [], "error": f"no drills found under {evals_dir / 'drills'}", "evals_dir": str(evals_dir)}
    if not ids and inject_n and inject_n < len(drills):
        rng = random.Random(seed)
        drills = rng.sample(drills, inject_n)
    records = []
    for drill in drills:
        sample_dir = evals_dir / "sample-projects" / drill.get("project", "")
        if not sample_dir.is_dir():
            records.append({"kind": "drill", "ts": now_iso(), "drill_id": drill["id"], "project": drill.get("project"),
                            "verdict": "error", "error": f"sample project missing: {sample_dir}", "caught_by": [], "stages": {}})
            continue
        records.append(run_drill(sample_dir, drill, reviewers=reviewers, do_review=do_review, review_fn=review_fn, keep=keep))
    return {"ok": all(r.get("verdict") != "error" for r in records), "records": records, "evals_dir": str(evals_dir),
            "cleanup": swept}


def format_drill_table(records: list[dict]) -> str:
    rows = [("drill", "kind", "expected", "caught by", "verdict")]
    for r in records:
        rows.append((str(r.get("drill_id")), str(r.get("bug_kind") or "-"), ",".join(r.get("expected_catchers") or []) or "-",
                     ",".join(r.get("caught_by") or []) or ("error: " + str(r.get("error"))[:50] if r.get("error") else "nothing"),
                     str(r.get("verdict"))))
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)) for row in rows]
    lines.insert(1, "  ".join("-" * w for w in widths))
    for r in records:
        for name, why in ((r.get("review") or {}).get("reviewer_errors") or {}).items():
            lines.append(f"{r.get('drill_id')}: {name} failed ({why})")
    return "\n".join(lines)


def record_results(records: list[dict], project: Path | None, evals_dir: Path) -> str:
    from lib.core import append_metric, is_initialized
    if project and is_initialized(project):
        for rec in records:
            append_metric(project, "drill", **{k: v for k, v in rec.items() if k not in ("kind", "ts")})
        return str(Path(project) / ".errorlimit" / "metrics.jsonl")
    path = Path(evals_dir) / "results" / "drills.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, default=str) + "\n")
    return str(path)
