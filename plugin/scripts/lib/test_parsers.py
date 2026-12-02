from __future__ import annotations

import re
from pathlib import Path

RUNNERS = ("pytest", "unittest", "jest", "vitest", "mocha", "go", "cargo")
TEST_FILE_SUFFIXES = {".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rs"}
_JS_SUFFIXES = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx"}
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


def _base(unparsed: bool = False) -> dict:
    return {"passed": 0, "failed": 0, "errors": 0, "skipped": 0, "collected": 0,
            "ok": False, "failing_tests": [], "unparsed": unparsed}


def _dedupe(items) -> list:
    seen, out = set(), []
    for item in items:
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


_RUNNER_HINTS = (("pytest", re.compile(r"\bpytest\b")), ("unittest", re.compile(r"\bunittest\b")),
                 ("vitest", re.compile(r"\bvitest\b")), ("jest", re.compile(r"\bjest\b")),
                 ("mocha", re.compile(r"\bmocha\b")), ("go", re.compile(r"\bgo\s+test\b")),
                 ("cargo", re.compile(r"\bcargo\s+(?:test|nextest)\b")),
                 ("generic-exit-code", re.compile(r"\bnode\s+\S*(?:rig|run|test)\S*\.js\b|\s--(?:check|self-test)\b")))


def detect_runner(command: str) -> str:
    text = (command or "").lower()
    for name, pat in _RUNNER_HINTS:
        if pat.search(text):
            return name
    return "auto"


_PYTEST_TAIL = re.compile(
    r"^(?:=+ )?((?:\d+ [a-z]+(?: [a-z]+)?, )*\d+ [a-z]+(?: [a-z]+)?|no tests ran) in \d+(?:\.\d+)?s\b", re.M)
_PYTEST_PAIR = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)\b")
_PYTEST_FAILED = re.compile(r"^(?:FAILED|ERROR) (\S+)(?: - .*)?$", re.M)


def _parse_pytest(text: str):
    tails = _PYTEST_TAIL.findall(text)
    if not tails:
        return None
    res = _base()
    line = tails[-1]
    if "no tests ran" not in line:
        for num, word in _PYTEST_PAIR.findall(line):
            n = int(num)
            if word in ("passed", "xpassed"):
                res["passed"] += n
            elif word == "failed":
                res["failed"] += n
            elif word.startswith("error"):
                res["errors"] += n
            else:
                res["skipped"] += n
    res["collected"] = res["passed"] + res["failed"] + res["errors"] + res["skipped"]
    res["failing_tests"] = _dedupe(_PYTEST_FAILED.findall(text))
    return res


_UT_RAN = re.compile(r"^Ran (\d+) tests? in [\d.]+s", re.M)
_UT_RESULT = re.compile(r"^(OK|FAILED)(?: \((.*)\))?\s*$", re.M)
_UT_FAIL = re.compile(r"^(?:FAIL|ERROR): (\S+) \(([\w.]+)\)", re.M)


def _parse_unittest(text: str):
    ran = _UT_RAN.findall(text)
    if not ran:
        return None
    res = _base()
    res["collected"] = int(ran[-1])
    details = {}
    last = None
    for last in _UT_RESULT.finditer(text):
        pass
    if last is not None and last.group(2):
        for part in last.group(2).split(","):
            key, _, val = part.strip().partition("=")
            if val.strip().isdigit():
                details[key.strip()] = int(val)
    res["failed"] = details.get("failures", 0) + details.get("unexpected successes", 0)
    res["errors"] = details.get("errors", 0)
    res["skipped"] = details.get("skipped", 0)
    res["passed"] = max(0, res["collected"] - res["failed"] - res["errors"] - res["skipped"])
    names = [dotted if dotted.endswith("." + name) else dotted + "." + name
             for name, dotted in _UT_FAIL.findall(text)]
    res["failing_tests"] = _dedupe(names)
    return res


_JEST_TESTS = re.compile(r"^Tests:\s+(.+)$", re.M)
_JEST_PAIR = re.compile(r"(\d+) (failed|passed|skipped|todo|total)\b")
_JEST_BULLET = re.compile(r"^\s*● (.+?)\s*$", re.M)


def _parse_jest(text: str):
    lines = _JEST_TESTS.findall(text)
    if not lines:
        return _base() if "No tests found" in text else None
    res = _base()
    for num, word in _JEST_PAIR.findall(lines[-1]):
        n = int(num)
        if word == "passed":
            res["passed"] = n
        elif word == "failed":
            res["failed"] = n
        elif word == "total":
            res["collected"] = n
        else:
            res["skipped"] += n
    if not res["collected"]:
        res["collected"] = res["passed"] + res["failed"] + res["skipped"]
    if "Test suite failed to run" in text:
        res["errors"] += 1
    names = [b for b in _JEST_BULLET.findall(text)
             if not b.startswith(("Test suite failed to run", "Console"))]
    res["failing_tests"] = _dedupe(names)
    return res


_VITEST_TESTS = re.compile(r"^\s*Tests\s+(.+?)\s*\((\d+)\)\s*$", re.M)
_VITEST_PAIR = re.compile(r"(\d+) (failed|passed|skipped|todo)\b")
_VITEST_FAIL = re.compile(r"^\s*(?:FAIL|×|✗)\s+(.+?)(?:\s+\d+ms)?\s*$", re.M)


def _parse_vitest(text: str):
    last = None
    for last in _VITEST_TESTS.finditer(text):
        pass
    if last is None:
        return _base() if "No test files found" in text else None
    res = _base()
    res["collected"] = int(last.group(2))
    for num, word in _VITEST_PAIR.findall(last.group(1)):
        n = int(num)
        if word == "passed":
            res["passed"] = n
        elif word == "failed":
            res["failed"] = n
        else:
            res["skipped"] += n
    names = _VITEST_FAIL.findall(text)
    nested = [n for n in names if " > " in n]
    res["failing_tests"] = _dedupe(nested or names)
    return res


_MOCHA_COUNT = re.compile(r"^\s*(\d+) (passing|failing|pending)\b", re.M)
_MOCHA_ITEM = re.compile(r"^(\s*)(\d+)\) (.+?):?\s*$")


def _parse_mocha(text: str):
    counts = dict((word, int(num)) for num, word in _MOCHA_COUNT.findall(text))
    if "passing" not in counts:
        return _base() if "No test files found" in text else None
    res = _base()
    res["passed"] = counts["passing"]
    res["failed"] = counts.get("failing", 0)
    res["skipped"] = counts.get("pending", 0)
    res["collected"] = res["passed"] + res["failed"] + res["skipped"]
    lines = text.splitlines()
    first: dict = {}
    for i, line in enumerate(lines):
        m = _MOCHA_ITEM.match(line)
        if not m or m.group(2) in first:
            continue
        name = m.group(3)
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if nxt.strip().endswith(":") and len(nxt) - len(nxt.lstrip()) > len(m.group(1)):
            name = f"{name} > {nxt.strip().rstrip(':')}"
        first[m.group(2)] = name
    res["failing_tests"] = _dedupe(first[k] for k in sorted(first, key=int))
    return res


_GO_TEST = re.compile(r"^--- (PASS|FAIL|SKIP): (\S+)", re.M)
_GO_PKG = re.compile(r"^(ok|FAIL|\?)\s+(\S+)\s*(.*)$", re.M)


def _parse_go(text: str):
    tests = _GO_TEST.findall(text)
    pkgs = _GO_PKG.findall(text)
    if not tests and not pkgs and not re.search(r"^(PASS|FAIL)\s*$", text, re.M):
        return None
    res = _base()
    failing = []
    for status, name in tests:
        if status == "PASS":
            res["passed"] += 1
        elif status == "FAIL":
            res["failed"] += 1
            failing.append(name)
        else:
            res["skipped"] += 1
    for status, pkg, rest in pkgs:
        if "build failed" in rest or "setup failed" in rest:
            res["errors"] += 1
            failing.append(f"{pkg} [build failed]")
        elif not tests and status == "ok" and "no tests to run" not in rest:
            res["passed"] += 1
            res["granularity"] = "package"
        elif not tests and status == "FAIL":
            res["failed"] += 1
            failing.append(pkg)
    res["collected"] = res["passed"] + res["failed"] + res["skipped"]
    res["failing_tests"] = _dedupe(failing)
    return res


_CARGO_RESULT = re.compile(r"^test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed; (\d+) ignored", re.M)
_CARGO_FAILED = re.compile(r"^test (\S+) \.\.\. FAILED$", re.M)


def _parse_cargo(text: str):
    results = _CARGO_RESULT.findall(text)
    if not results:
        if "could not compile" in text or re.search(r"^error(?:\[E\d+\])?:", text, re.M):
            res = _base()
            res["errors"] = 1
            res["failing_tests"] = ["build failed"]
            return res
        return None
    res = _base()
    for passed, failed, ignored in results:
        res["passed"] += int(passed)
        res["failed"] += int(failed)
        res["skipped"] += int(ignored)
    res["collected"] = res["passed"] + res["failed"] + res["skipped"]
    res["failing_tests"] = _dedupe(_CARGO_FAILED.findall(text))
    return res


_GENERIC_LINE = re.compile(r"(?<![\w./-])(\d+)(?:\s*/\s*(\d+))?\s+(passed|ok|checks)\b", re.I)
GENERIC = "generic-exit-code"


def _parse_generic(text: str, exit_code: int):
    matches = _GENERIC_LINE.findall(text)
    if not matches or exit_code != 0:
        return None
    passed, total, _word = matches[-1]
    res = _base()
    res["passed"] = int(passed)
    res["collected"] = int(total or passed)
    res["failed"] = max(0, res["collected"] - res["passed"])
    res["granularity"] = "generic"
    return res


_PARSERS = {"cargo": _parse_cargo, "unittest": _parse_unittest, "go": _parse_go, "pytest": _parse_pytest,
            "vitest": _parse_vitest, "jest": _parse_jest, "mocha": _parse_mocha}


def parse_test_output(runner: str, stdout: str, stderr: str, exit_code: int) -> dict:
    text = _ANSI.sub("", (stdout or "") + "\n" + (stderr or ""))
    names = [runner] if runner in _PARSERS else ([] if runner == GENERIC else list(_PARSERS))
    res, used = None, runner
    for name in names:
        res = _PARSERS[name](text)
        if res is not None:
            used = name
            break
    if res is None and runner in (GENERIC, "auto"):
        res = _parse_generic(text, exit_code)
        used = GENERIC if res is not None else used
    if res is None:
        res = _base(unparsed=True)
    res["runner"] = used
    res["exit_code"] = exit_code
    res["ok"] = bool(exit_code == 0 and not res["unparsed"] and res["collected"] > 0
                     and res["passed"] > 0 and res["failed"] == 0 and res["errors"] == 0)
    return res


ACCEPTANCE_ID = re.compile(r"\b([A-Z]{1,3}\d{1,3}-A\d{1,3})\b")
_ACCEPT_LINE = re.compile(r"\bacceptance\s*:\s*([^\n]*)", re.I)
_PY_DEF = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
_JS_DEF = re.compile(r"""^\s*(?:it|test)(?:\.(?:only|skip|concurrent|each))?\s*\(\s*['"`]([^'"`]+)['"`]""")
_GO_DEF = re.compile(r"^func\s+(Test\w+)\s*\(")
_RS_DEF = re.compile(r"^\s*(?:pub\s+)?(?:async\s+)?fn\s+(\w+)\s*\(")
_RS_ATTR = re.compile(r"#\[\s*(?:\w+::)*test\b")
_ABOVE_PREFIXES = ("#", "//", "@", "/*", "*", "--")


def ids_in(text: str) -> set:
    return set(ACCEPTANCE_ID.findall(text.upper().replace("_", "-")))


def _test_name(suffix: str, lines: list, i: int):
    line = lines[i]
    if suffix == ".py":
        m = _PY_DEF.match(line)
    elif suffix in _JS_SUFFIXES:
        m = _JS_DEF.match(line)
    elif suffix == ".go":
        m = _GO_DEF.match(line)
    elif suffix == ".rs":
        m = _RS_DEF.match(line)
        if m and not any(_RS_ATTR.search(lines[j]) for j in range(max(0, i - 3), i)):
            m = None
    else:
        m = None
    return m.group(1) if m else None


def scan_test_file(path: Path) -> list:
    try:
        lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
    except OSError:
        return []
    defs = [(i, name) for i in range(len(lines)) for name in [_test_name(path.suffix, lines, i)] if name]
    if not defs:
        return []
    spans = []
    for start, name in defs:
        j = start - 1
        while j >= 0 and lines[j].strip().startswith(_ABOVE_PREFIXES):
            j -= 1
        spans.append((j + 1, start, name))
    out = []
    for k, (above, start, name) in enumerate(spans):
        end = spans[k + 1][0] if k + 1 < len(spans) else len(lines)
        ids = ids_in(name)
        for line in lines[above:end]:
            m = _ACCEPT_LINE.search(line)
            if m:
                ids |= ids_in(m.group(1))
        out.append({"name": name, "line": start + 1, "ids": ids})
    header = set()
    for line in lines[:spans[0][0]]:
        m = _ACCEPT_LINE.search(line)
        if m:
            header |= ids_in(m.group(1))
    for t in out:
        t["ids"] |= header
    return out


def is_test_name(parts: tuple) -> bool:
    n, suffix = parts[-1], Path(parts[-1]).suffix
    if suffix not in TEST_FILE_SUFFIXES or any(
            part.startswith(".") or part in ("__pycache__", "node_modules", "target") for part in parts):
        return False
    if suffix == ".py":
        return n.startswith("test") or n.endswith("_test.py")
    if suffix == ".go":
        return n.endswith("_test.go")
    return suffix not in _JS_SUFFIXES or ".test." in n or ".spec." in n


def find_test_files(base: Path, exclude=()) -> list:
    base = Path(base)
    if not base.is_dir():
        return []
    excluded = [Path(e).resolve() for e in exclude]
    return [p for p in sorted(base.rglob("*")) if p.is_file() and is_test_name(p.relative_to(base).parts)
            and not any(p.resolve() == e or e in p.resolve().parents for e in excluded)]


_DOTTED = re.compile(r"^[\w.]+$")
_PLACEHOLDER = re.compile(r"\$\{[^}]*\}")


def _name_pattern(name: str) -> str:
    return ".+?".join(re.escape(part) for part in _PLACEHOLDER.split(name))


def test_failed(failing: list, relpath: str, name: str) -> bool:
    rel = relpath.replace("\\", "/")
    pattern = _name_pattern(name)
    for entry in failing:
        e = entry.strip()
        if "::" in e:
            epath, _, rest = e.partition("::")
            last = rest.split("::")[-1].split("[")[0]
            pathlike = "/" in epath or "." in epath
            if re.fullmatch(pattern, last) and (not pathlike or epath == rel or rel.endswith(epath) or epath.endswith(rel)):
                return True
        elif e == rel or e.endswith("/" + rel):
            return True
        elif _DOTTED.match(e):
            if e.split(".")[-1] == name:
                return True
        elif re.fullmatch(f"(?:.* )?{pattern}", e, re.S):
            return True
    return False


def map_acceptance(root: Path, runs: dict) -> dict:
    acc: dict = {}
    for kind in ("visible", "hidden"):
        spec = runs.get(kind)
        if not spec:
            continue
        result = spec.get("result") or {}
        executed = bool(result) and not result.get("unparsed") and result.get("collected", 0) > 0
        failing = list(result.get("failing_tests") or [])
        for base in spec.get("dirs", ()):
            for f in find_test_files(base, spec.get("exclude", ())):
                rel = f.resolve().relative_to(Path(root).resolve()).as_posix()
                for t in scan_test_file(f):
                    if not t["ids"]:
                        continue
                    tid = f"{rel}::{t['name']}"
                    passed = executed and not test_failed(failing, rel, t["name"])
                    for aid in sorted(t["ids"]):
                        slot = acc.setdefault(aid, {"visible": [], "hidden": [], "failed": []})
                        slot[kind if passed else "failed"].append(tid)
    for slot in acc.values():
        slot["passed"] = bool(slot["visible"] or slot["hidden"]) and not slot["failed"]
    return acc
