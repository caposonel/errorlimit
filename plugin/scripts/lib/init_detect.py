from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from lib.core import read_text

RUFF_DEFAULT = "ruff check --isolated --select E9,F --extend-exclude tests/hidden ."
RUFF_OWN = "ruff check --extend-exclude tests/hidden ."
PYTEST_CMD = "python3 -m pytest -q tests --ignore=tests/hidden"
PYTEST_HIDDEN = "python3 -m pytest -q tests/hidden"
RIG_NAMES = ("test/rig.js", "test/run.js")
ELECTRON_RUNTIME = "Electron (electron.exe)"
NO_TESTS_LINE = ("no tests found: features stay UNVERIFIED until `errorlimit gen-tests` writes the first tests from "
                 "the brief; the default test command is kept until then")


def _candidate(signal: str, test_command: str, hidden: str = "", runner: str = "auto", note: str = "") -> dict:
    return {"signal": signal, "test_command": test_command, "hidden_test_command": hidden, "runner": runner, "note": note}


def _package(root: Path) -> dict:
    if not (root / "package.json").is_file():
        return {}
    try:
        data = json.loads(read_text(root / "package.json") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _js_candidates(root: Path, pkg: dict) -> list[dict]:
    out = []
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    deps = {**(pkg.get("devDependencies") or {}), **(pkg.get("dependencies") or {})}
    test_script = str(scripts.get("test") or "")
    if test_script and "no test specified" not in test_script:
        if "vitest" in deps or "vitest" in test_script:
            out.append(_candidate("package.json scripts.test (vitest)", "npx vitest run tests --exclude tests/hidden",
                                  "npx vitest run tests/hidden", "vitest"))
        elif "jest" in deps or "jest" in test_script:
            out.append(_candidate("package.json scripts.test (jest)", "npx jest tests --testPathIgnorePatterns tests/hidden",
                                  "npx jest tests/hidden", "jest"))
        else:
            out.append(_candidate("package.json scripts.test", "npm test", "", "auto",
                                  f"runs `{test_script}`; hidden tests: leave empty unless the script takes a path"))
    for rel in RIG_NAMES:
        if (root / rel).is_file():
            out.append(_candidate(rel, f"node {rel}", "", "generic-exit-code",
                                  "hand-written rig: exit code 1 on failure; accepted only when it prints "
                                  "`N/M passed` (or `N ok` / `N checks`) and exits 0; no hidden half"))
    return out


def _check_commands(root: Path) -> list[str]:
    checks = []
    if (root / "test").is_dir():
        for p in sorted((root / "test").glob("*rig*.js")):
            rel = p.relative_to(root).as_posix()
            if rel not in RIG_NAMES:
                checks.append(f"node {rel}")
    if (root / "tools").is_dir():
        for p in sorted((root / "tools").glob("*.js")):
            text = read_text(p)
            flag = next((f for f in ("--check", "--self-test") if f in text), None)
            if flag:
                checks.append(f"node tools/{p.name} {flag}")
    return checks


def _windows_only(root: Path) -> list[dict]:
    run_cmd = root / "test" / "run.cmd"
    if not run_cmd.is_file():
        return []
    text = read_text(run_cmd)
    called = sorted({m.replace("\\", "/") for m in re.findall(r"((?:test|tools)[\\/][\w.-]+\.js)", text)})
    electron = "ELECTRON_RUN_AS_NODE" in text or "electron" in text.lower()
    return [{"path": "test/run.cmd", "runtime": ELECTRON_RUNTIME if electron else "Windows cmd",
             "files": called,
             "wsl_equivalent": " && ".join(f"node {f}" for f in called) or "node test/<file>.js for each file run.cmd calls"}]


def _python_candidates(root: Path) -> list[dict]:
    tests = [p for p in root.glob("tests/**/*.py") if p.name.startswith("test") or p.name.endswith("_test.py")]
    tests += list(root.glob("test_*.py"))
    tests = [p for p in tests if "hidden" not in p.relative_to(root).parts][:50]
    setup_cfg = read_text(root / "setup.cfg")
    has_cfg = ("[tool.pytest" in read_text(root / "pyproject.toml") or (root / "pytest.ini").is_file()
               or "[tool:pytest]" in setup_cfg)
    if not tests and not has_cfg:
        return []
    texts = [read_text(p) for p in tests]
    uses_unittest = any("unittest" in t for t in texts)
    uses_pytest = has_cfg or any("pytest" in t for t in texts)
    if uses_unittest and not uses_pytest:
        return [_candidate("unittest test files (no pytest configuration)",
                           "python3 -m unittest discover -s tests -p 'test*.py'",
                           "python3 -m unittest discover -s tests/hidden -p 'test*.py'", "unittest")]
    return [_candidate("pytest (tests/*.py or pytest configuration)", PYTEST_CMD, PYTEST_HIDDEN, "pytest")]


def _ruff(root: Path, python_tests: bool) -> str:
    if not shutil.which("ruff") or not (python_tests or any(root.glob("*.py")) or any(root.glob("*/*.py"))):
        return ""
    own = (root / "ruff.toml").is_file() or (root / ".ruff.toml").is_file() or "[tool.ruff" in read_text(root / "pyproject.toml")
    return RUFF_OWN if own else RUFF_DEFAULT


def detect_tests(root: Path) -> dict:
    root = Path(root)
    pkg = _package(root)
    candidates = _js_candidates(root, pkg)
    scripts = pkg.get("scripts") if isinstance(pkg.get("scripts"), dict) else {}
    python = _python_candidates(root)
    lint = [x for x in ("npm run lint" if scripts.get("lint") else "", _ruff(root, bool(python))) if x]
    candidates += python
    if (root / "go.mod").is_file():
        candidates.append(_candidate("go.mod", "go test ./...", "go test ./tests/hidden/...", "go"))
    if (root / "Cargo.toml").is_file():
        candidates.append(_candidate("Cargo.toml", "cargo test", "", "cargo", "hidden tests: leave empty"))
    checks = _check_commands(root)
    windows_only = _windows_only(root)
    return {"candidates": candidates, "checks": checks, "lint": " && ".join(lint), "windows_only": windows_only,
            "no_tests": not candidates and not checks and not windows_only,
            "proposal": candidates[0] if candidates else None}


def lint_command(det: dict) -> str:
    return " && ".join(det["checks"] + ([det["lint"]] if det["lint"] else []))


def render_detection(det: dict) -> list[str]:
    lines = ["test detection:"]
    for c in det["candidates"]:
        line = f"  {c['signal']}: test_command `{c['test_command']}`"
        if c["hidden_test_command"]:
            line += f"; hidden `{c['hidden_test_command']}`"
        if c["note"]:
            line += f" ({c['note']})"
        lines.append(line)
    for w in det["windows_only"]:
        lines.append(f"  {w['path']}: Windows-only ({w['runtime']}); WSL equivalent: {w['wsl_equivalent']}. That runtime "
                     "cannot run here, so those checks are owner acceptance events "
                     "(`errorlimit accept --observation`).")
    if det["checks"] or det["lint"]:
        lines.append("  check commands (lint_command, written by the first init): " + lint_command(det))
    if det["no_tests"]:
        lines.append("  " + NO_TESTS_LINE)
    if det["proposal"]:
        lines.append(f"  proposed test_command: `{det['proposal']['test_command']}`")
    return lines
