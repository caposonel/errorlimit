from __future__ import annotations

import re
import shlex
from pathlib import Path

from lib import test_parsers as tp
from lib.drill import test_runner_command
from lib.shell import run_command

TIMEOUT = re.compile(r"timed out in \d+ ?ms|Exceeded timeout of \d+ ?ms|Timeout of \d+ ?ms exceeded|Timeout >\s*[\d.]+ ?s",
                     re.I)


def timed_out(names: list[str], text: str) -> list[str]:
    spots = sorted((m.start(), m.end(), n) for n in names for alias in {n, _split(n)[1]}
                   for m in re.finditer(rf"(?<![\w/]){re.escape(alias)}(?!\w)", text))
    out = []
    for name in names:
        for start, end, _ in (s for s in spots if s[2] == name):
            nxt = next((s for s, _, other in spots if s >= end and other != name), len(text))
            if TIMEOUT.search(text[end:nxt]):
                out.append(name)
                break
    return out


def _split(entry: str) -> tuple[str, str]:
    if "::" in entry:
        path, _, rest = entry.partition("::")
        return path.strip(), rest.split("::")[-1].split("[")[0]
    parts = re.split(r" > | › ", entry)
    return (parts[0].strip() if len(parts) > 1 else ""), parts[-1].strip()


def _file_of(root: Path, entry: str, files: list[Path]) -> tuple[str, str] | None:
    path, name = _split(entry)
    if path and (root / path).is_file():
        return Path(path).as_posix(), name
    for f in files:
        if any(t["name"] == name for t in tp.scan_test_file(f)):
            return f.relative_to(root).as_posix(), name
    return None


def passed_alone(root: Path, cfg: dict, run: dict | None, bases: list[str], skip: list[str]) -> list[dict]:
    if not run or run.get("timed_out") or run.get("not_run"):
        return []
    text = run["stdout"] + "\n" + run["stderr"]
    parsed = tp.parse_test_output(tp.detect_runner(run["command"]), run["stdout"], run["stderr"], run["exit_code"])
    slow = timed_out(list(parsed.get("failing_tests") or []), text)
    if not slow:
        return []
    files = [f for b in bases for f in tp.find_test_files(root / b, [root / s for s in skip])]
    by_file: dict[str, list[tuple[str, str]]] = {}
    for entry in slow:
        found = _file_of(root, entry, files)
        if found:
            by_file.setdefault(found[0], []).append((entry, found[1]))
    out = []
    for rel, tests in by_file.items():
        argv, runner = test_runner_command(cfg, rel)
        if argv is None:
            continue
        res = run_command(shlex.join(argv), root, float(cfg.get("verify_timeout_s") or 600))
        alone = tp.parse_test_output(runner, res["stdout"], res["stderr"], 124 if res["exit_code"] is None else res["exit_code"])
        if res["timed_out"] or alone["unparsed"] or not alone["collected"]:
            continue
        ids = {t["name"]: sorted(t["ids"]) for t in tp.scan_test_file(root / rel)}
        out += [{"entry": entry, "test": f"{rel}::{name}", "examples": ids.get(name, []), "alone_s": res["elapsed_s"]}
                for entry, name in tests if not tp.test_failed(alone["failing_tests"], rel, name)]
    return out


def lines(slow: list[dict]) -> list[str]:
    return [("a hidden test for " + (", ".join(s["examples"]) or "no marked example") if s.get("hidden") else s["test"])
            + f" was slow under load: it timed out in the full run and passed when its file ran again alone (in {s['alone_s']:g} s)"
            for s in slow]
