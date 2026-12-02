from __future__ import annotations

import importlib.util
import io
import os
import re
import subprocess
import sys
import time
import tokenize
from pathlib import Path

from lib import core
from lib.approved_commands import refusals, unapproved
from lib.shell import run_command, shell_argv

FLIPS = {"==": "!=", "!=": "==", "<": "<=", "<=": "<", ">": ">=", ">=": ">", "+": "-", "-": "+",
         "and": "or", "or": "and", "True": "False", "False": "True"}


def find_mutants(source: str) -> list:
    out = []
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(source).readline))
    except (tokenize.TokenError, SyntaxError, IndentationError):
        return out
    for tok in tokens:
        if tok.type in (tokenize.OP, tokenize.NAME) and tok.string in FLIPS and tok.start[0] == tok.end[0]:
            out.append({"line": tok.start[0], "col": tok.start[1], "end": tok.end[1],
                        "before": tok.string, "after": FLIPS[tok.string]})
    return out


def apply_mutant(source: str, mutant: dict) -> str:
    lines = source.splitlines(keepends=True)
    line = lines[mutant["line"] - 1]
    if line[mutant["col"]:mutant["end"]] != mutant["before"]:
        raise ValueError("mutant does not match source")
    lines[mutant["line"] - 1] = line[:mutant["col"]] + mutant["after"] + line[mutant["end"]:]
    return "".join(lines)


def spread(items: list, n: int) -> list:
    if n <= 0 or not items:
        return []
    if len(items) <= n:
        return list(items)
    step = len(items) / n
    return [items[int(i * step)] for i in range(n)]


def changed_python_files(root: Path) -> list:
    files = set()
    for args in (("diff", "--name-only", "HEAD"), ("ls-files", "--others", "--exclude-standard")):
        try:
            proc = core.git(root, *args)
        except Exception:
            continue
        if getattr(proc, "returncode", 1) != 0:
            continue
        files.update(line.strip() for line in (proc.stdout or "").splitlines() if line.strip())
    return sorted(f for f in files if f.endswith(".py") and not f.startswith(("tests/", ".errorlimit/"))
                  and "/tests/" not in f and (Path(root) / f).is_file())


def _run(command: str, root: Path, timeout: float) -> int:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    res = run_command(command, root, timeout, env)
    return 124 if res["timed_out"] else res["exit_code"]


def mutmut_available() -> bool:
    return importlib.util.find_spec("mutmut") is not None


def run_mutmut(root: Path, timeout: float) -> dict | None:
    if not mutmut_available():
        return None
    try:
        proc = subprocess.run([sys.executable, "-m", "mutmut", "run"], cwd=str(root), capture_output=True,
                              text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = proc.stdout + proc.stderr
    killed = _first_int(r"(?:🎉|\bkilled\b[:\s]*)\s*(\d+)", text)
    survived = _first_int(r"(?:🙁|\bsurvived\b[:\s]*)\s*(\d+)", text)
    if killed is None and survived is None:
        return None
    total = (killed or 0) + (survived or 0)
    return {"tool": "mutmut", "baseline_ok": True, "mutants": total, "killed": killed or 0, "survived": [],
            "survived_count": survived or 0, "score": round((killed or 0) / total, 3) if total else None,
            "files": [], "notes": ["mutmut ran over the whole project; `mutmut results` lists survivors"]}


def _first_int(pattern: str, text: str):
    m = re.search(pattern, text, re.I)
    return int(m.group(1)) if m else None


def mutate_quick(root: Path, files=None, test_command: str = None, max_mutants: int = 12,
                 timeout: float = 120.0, prefer_mutmut: bool = False) -> dict:
    root = Path(root).resolve()
    from_config = test_command is None
    if test_command is None:
        try:
            test_command = (core.load_config(root) or {}).get("test_command")
        except Exception:
            test_command = None
    test_command = test_command or "python3 -m pytest -q tests"
    targets = [str(f) for f in files] if files else changed_python_files(root)
    targets = [t for t in targets if (Path(t) if Path(t).is_absolute() else root / t).is_file()]
    report = {"tool": "builtin", "baseline_ok": None, "mutants": 0, "killed": 0, "survived": [], "survived_count": 0,
              "score": None, "files": targets, "notes": [], "test_command": test_command}
    if from_config and "test_command" in unapproved(root, core.load_config(root)):
        report["notes"] += refusals(root, core.load_config(root), ["test_command"])
        return report
    if prefer_mutmut:
        full = run_mutmut(root, timeout * 10)
        if full:
            return full
        report["notes"].append("mutmut unavailable or unreadable; used the builtin operator flips")
    elif mutmut_available():
        report["notes"].append("mutmut is installed; run `mutmut run` for a full pass")
    if not targets:
        report["notes"].append("no changed Python files found; pass --files")
        return report
    try:
        shell_argv(test_command)
    except OSError as exc:
        report["notes"].append(str(exc))
        return report
    t0 = time.monotonic()
    report["baseline_ok"] = _run(test_command, root, timeout) == 0
    if not report["baseline_ok"]:
        report["notes"].append("visible tests fail before any mutation; fix them first")
        return report
    per_file = max(1, max_mutants // len(targets))
    for rel in targets:
        path = Path(rel) if Path(rel).is_absolute() else root / rel
        original = path.read_text(encoding="utf-8")
        digest = core.sha256_text(original)
        stat = path.stat()
        for idx, m in enumerate(spread(find_mutants(original), per_file), 1):
            if report["mutants"] >= max_mutants:
                break
            try:
                core.atomic_write(path, apply_mutant(original, m))
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + idx * 1_000_000_000))
                killed = _run(test_command, root, timeout) != 0
            finally:
                core.atomic_write(path, original)
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
            if core.sha256_text(path.read_text(encoding="utf-8")) != digest:
                raise RuntimeError(f"restore failed for {rel}; check the file")
            report["mutants"] += 1
            if killed:
                report["killed"] += 1
            else:
                report["survived"].append({"file": rel, "line": m["line"], "before": m["before"], "after": m["after"]})
    report["survived_count"] = len(report["survived"])
    report["score"] = round(report["killed"] / report["mutants"], 3) if report["mutants"] else None
    report["duration_s"] = round(time.monotonic() - t0, 1)
    if report["mutants"] == 0:
        report["notes"].append("no operator sites found to mutate")
    return report


def render(report: dict) -> list:
    lines = []
    if report.get("baseline_ok") is False:
        lines.append("mutation check skipped: " + "; ".join(report["notes"]))
        return lines
    if report["mutants"]:
        lines.append(f"mutants {report['mutants']}, killed {report['killed']}, survived {report['survived_count']}"
                     f" (score {report['score']}, tool {report['tool']})")
    for s in report["survived"]:
        lines.append(f"  survived: {s['file']}:{s['line']} {s['before']} -> {s['after']} (no visible test noticed)")
    lines.extend(f"  note: {n}" for n in report["notes"])
    return lines
