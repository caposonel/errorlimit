from __future__ import annotations

import os
import re
import shlex
import tempfile
import time
from pathlib import Path
from typing import Any

from lib import test_parsers as tp
from lib.brief import split_frontmatter
from lib.core import LOG_FILE, STATE_DIR, CliError, append_metric, atomic_write, load_features, load_state, log_event, read_json, read_text
from lib.drill import test_runner_command
from lib.housekeeping import remove_tree
from lib.report import load_jsonl
from lib.retire import _examples, _test_files, retire_example_tests
from lib.review_clients import render_prompt, run_headless_agent
from lib.review_dry_run import _scratch
from lib.shell import run_command

VERDICTS = ("test_wrong", "code_wrong", "example_unclear", "brief_changed")
SAYS = {"test_wrong": "the test is wrong", "code_wrong": "the code is wrong", "example_unclear": "the example is unclear",
        "brief_changed": "the test checks only what the approved brief renamed or removed"}
REWRITES = 2
OUTPUT_MAX = 6000
OWNER = "ask the owner as before"
_LITERAL = re.compile(r"(['\"`])((?:(?!\1)[^\n]){4,200}?)\1")
_CALL = re.compile(r"\b\w+\([^()\n]{1,80}\)")
_NAME = re.compile(r"\bdef\s+(test\w+)")
_NUMBER = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])")


def _flat(text: str) -> str:
    return " ".join(str(text or "").split())


def examples_text(root: Path, ids: list[str]) -> str:
    active = _examples(load_features(root))
    return "\n".join(f"- {i}: given {a.get('given')}; when {a.get('when')}; then {a.get('then')}"
                     for i in ids if i in active for a in [active[i][1]]) or "(none in force)"


def _approved_brief(root: Path) -> tuple[str, str]:
    text = read_text(root / "BRIEF.md")
    fm, _ = split_frontmatter(text)
    return (text, str(fm.get("brief_id"))) if fm.get("status") == "approved" and fm.get("brief_id") else ("", "")


def _old(root: Path, ids: list[str], brief_id: str) -> bool:
    active = _examples(load_features(root))
    return bool(brief_id and ids) and all(i in active and active[i][0].get("brief_id") != brief_id for i in ids)


def rewrites(root: Path, example: str) -> int:
    return sum(example in (r.get("examples") or []) for r in load_jsonl(Path(root) / STATE_DIR / LOG_FILE)
               if r.get("kind") == "judge_rewrite")


def _secrets(items: list[dict], allowed: str) -> tuple[set, set]:
    words, numbers = set(), set()
    for source in (it["source"] for it in items if it["hidden"]):
        words |= {_flat(m.group(2)).lower() for m in _LITERAL.finditer(source)} | {m.group(0).lower() for m in _CALL.finditer(source)}
        words |= {n.lower() for n in _NAME.findall(source)}
        numbers |= set(_NUMBER.findall(source)) - set(_NUMBER.findall(allowed))
    return {w for w in words if len(w) >= 4}, numbers


def clean(text: str, secrets: tuple[set, set], fallback: str) -> str:
    flat = _flat(text).lower()
    leaks = any(w in flat for w in secrets[0]) or bool(set(_NUMBER.findall(flat)) & secrets[1]) or "tests/hidden" in flat
    return fallback if leaks or not flat else _flat(text)


def _found(root: Path, ev: Any, hidden_paths: list[str]) -> str | None:
    if not isinstance(ev, dict):
        return None
    rel, quote = str(ev.get("file") or "").replace("\\", "/").removeprefix("./"), _flat(ev.get("quote"))
    if (len(quote) < 8 or not rel or rel.startswith(("/", ".errorlimit/")) or ".." in rel.split("/")
            or any(rel == h.rstrip("/") or rel.startswith(h.rstrip("/") + "/") for h in hidden_paths)):
        return None
    return rel if (root / rel).is_file() and quote in _flat(read_text(root / rel)) else None


def ask(root: Path, items: list[dict], run_dir: Path, hidden_paths: list[str]) -> tuple[list[dict], dict]:
    from lib.review_gen_tests import _helpers
    brief, brief_id = _approved_brief(root)
    ids = sorted({i for it in items for i in it["ids"]})
    tests = "\n\n".join(f"### {it['key']}" + " (a hidden test)" * it["hidden"] + " (from an earlier brief)" * it["old"]
                        + f"\nexamples: {', '.join(it['ids']) or 'none marked'}\n```\n{it['source'].rstrip()}\n```\n"
                        + f"output of the test run again on its own:\n```\n{it['output'].rstrip()}\n```" for it in items)
    prompt = render_prompt("judge", EXAMPLES=examples_text(root, ids), TESTS=tests, HELPERS=_helpers(root / "tests"),
                           BRIEF=brief if any(it["old"] for it in items) else "(no test here is from an earlier brief)")
    atomic_write(run_dir / "prompt.md", prompt)
    start = time.monotonic()
    res = run_headless_agent("critic", prompt, root, 900, max_turns=40, model_override="sonnet")
    meta = {"seconds": round(time.monotonic() - start), "error": None if res["ok"] else res.get("error")}
    atomic_write(run_dir / "response.txt", res.get("text") or "")
    data = res.get("json") if res["ok"] else None
    answers = {str(a.get("test")): a for a in (data if isinstance(data, list) else []) if isinstance(a, dict)}
    out = []
    for it in items:
        a = answers.get(it["key"]) or answers.get(it["test"]) or {}
        verdict = a.get("verdict") if a.get("verdict") in VERDICTS else None
        found = [f for e in a.get("evidence") or [] if (f := _found(root, e, hidden_paths))]
        proved = {"test_wrong": any(not f.startswith("tests/") and f not in ("features.json", "BRIEF.md") for f in found),
                  "brief_changed": it["old"] and "BRIEF.md" in found, "code_wrong": True,
                  "example_unclear": bool(_flat(a.get("question")))}.get(str(verdict), False)
        out.append({**it, "verdict": verdict, "proved": proved, "why": _flat(a.get("why"))[:600],
                    "question": _flat(a.get("question"))[:400],
                    "evidence": [e for e in a.get("evidence") or [] if _found(root, e, hidden_paths)]})
    return out, meta


def name_of(v: dict) -> str:
    return f"the hidden test for {', '.join(v['ids']) or 'no marked example'}" if v["hidden"] else v["key"]


def fallback(root: Path, v: dict) -> str:
    active = _examples(load_features(root))
    return "the code does not do what " + "; ".join(f"{i} says: then {active[i][1].get('then')}" if i in active else i
                                                    for i in v["ids"])


def say(root: Path, v: dict, secrets: tuple[set, set]) -> str:
    name = name_of(v)
    if v["verdict"] is None:
        return f"{name}: the checker gave no verdict; {OWNER}"
    if v["verdict"] == "code_wrong":
        return f"{name}: the code is wrong: {clean(v['why'], secrets, fallback(root, v))}"
    if v["verdict"] == "example_unclear":
        return (f"{name}: the example is unclear; ask the owner this one question about it: "
                + clean(v["question"], secrets, f"what should happen in {', '.join(v['ids'])}?") if v["proved"]
                else f"{name}: the example is unclear and the checker wrote no question; {OWNER}")
    why = "" if v["hidden"] else f": {clean(v['why'], secrets, '')}".rstrip(": ")
    missing = ("this test is of the open brief, not an earlier one" if v["verdict"] == "brief_changed" and not v["old"]
               else "it quoted nothing from the approved brief" if v["verdict"] == "brief_changed"
               else "no quote it gave was found in an application file")
    return f"{name}: {SAYS[v['verdict']]}{why}" + (" (proved)" if v["proved"] else f" (not proved: {missing}; {OWNER})")


def _finding(v: dict) -> str:
    return v["why"] + "".join(f'; proof: {e.get("file")}: "{_flat(e.get("quote"))}"' for e in v["evidence"])


def note(verdicts: list[dict]) -> str:
    return ("## Why the tests these replace were taken out (this adds to the task above)\n\nAn independent checker ran the "
            "old tests again on their own against the code and found them wrong:\n"
            + "\n".join(f"- {v['key']} ({', '.join(v['ids'])}): {_finding(v)}" for v in verdicts)
            + "\n\nWrite the tests again from the examples; do not repeat what the checker found wrong.")


def _run_alone(root: Path, cfg: dict, files: list, failing: set) -> list[dict]:
    tmp = Path(tempfile.mkdtemp(prefix="errorlimit-judge-"))
    items: list[dict] = []
    try:
        box = _scratch(root, tmp)
        env = {**os.environ, "PYTHONPATH": str(box) + os.pathsep + os.environ.get("PYTHONPATH", ""),
               "PYTHONDONTWRITEBYTECODE": "1", "COLUMNS": "400"}
        for kind, path, _ in files:
            rel = path.relative_to(root).as_posix()
            argv, runner = test_runner_command(cfg, rel)
            if argv is None:
                continue
            res = run_command(shlex.join(argv), box, float(cfg.get("verify_timeout_s") or 600), env)
            text = (res["stdout"] + "\n" + res["stderr"]).replace(str(box), "<project>").replace(box.as_posix(), "<project>")
            parsed = tp.parse_test_output(runner, res["stdout"], res["stderr"], 124 if res["exit_code"] is None else res["exit_code"])
            broke = res["timed_out"] or parsed["unparsed"] or not parsed["collected"]
            items += [{"key": f"{rel}::{t['name']}", "path": rel, "test": t["name"], "hidden": kind == "hidden",
                       "ids": sorted(t["ids"]), "source": read_text(path), "output": text[-OUTPUT_MAX:], "old": False}
                      for t in tp.scan_test_file(path) if t["ids"] & failing
                      and (broke or tp.test_failed(parsed["failing_tests"], rel, t["name"]))]
    finally:
        remove_tree(tmp)
    return items


def judge(root: Path) -> dict:
    from lib.review_gen_tests import dry_run_lines, gen_tests
    from lib.verify import _config
    root, cfg = Path(root), _config(Path(root))
    record = (load_state(root).get("last_verification") or {}).get("record")
    rec = read_json(root / record, None) if record else None
    if not isinstance(rec, dict):
        raise CliError("no verify record to judge; run `errorlimit verify` first")
    failing = {a for a, s in (rec.get("acceptance") or {}).items() if s.get("failed") or s.get("hidden_failed")}
    if not failing:
        return {"lines": [f"nothing to judge: the last verify ({rec.get('run_id')}) has no failing test of an approved example"]}
    files = [f for f in _test_files(root) if f[2] & failing]
    items = _run_alone(root, cfg, files, failing)
    if not items:
        return {"lines": [f"nothing to judge: the failing tests of {', '.join(sorted(failing))} pass when run alone now; "
                          "run `errorlimit verify` again"]}
    _, brief_id = _approved_brief(root)
    for it in items:
        it["old"] = _old(root, it["ids"], brief_id)
    run_dir = root / STATE_DIR / "review" / f"gen-tests-{time.strftime('%Y%m%d-%H%M%S')}-judge"
    verdicts, meta = ask(root, items, run_dir, cfg["hidden_test_paths"])
    secrets = _secrets(items, examples_text(root, sorted(failing)))
    lines = [f"judge: {len(items)} failing test(s) run again on their own and read by an independent checker "
             f"({meta['seconds']} s)" + (f"; it gave no answer: {meta['error']}" if meta["error"] else "")]
    lines += [say(root, v, secrets) for v in verdicts]
    held = {i for v in verdicts if v["verdict"] in ("code_wrong", "example_unclear", None) or not v["proved"] for i in v["ids"]}
    wrong = {i for v in verdicts if v["verdict"] in ("test_wrong", "brief_changed") and v["proved"] for i in v["ids"]}
    wrong = (wrong - held) & set(_examples(load_features(root)))
    over = sorted(i for i in wrong if rewrites(root, i) >= REWRITES)
    lines += [f"{i}: its tests were rewritten {REWRITES} times after the checker found them wrong; {OWNER}" for i in over]
    todo = sorted(wrong - set(over))
    out: dict[str, Any] = {"verdicts": [{k: v[k] for k in ("ids", "hidden", "verdict", "proved")} for v in verdicts],
                           "seconds": meta["seconds"], "rewritten": todo}
    if todo:
        mine = [v for v in verdicts if set(v["ids"]) & set(todo)]
        text, owed = retire_example_tests(root, todo, "independent checker: " + "; ".join(sorted({v["why"] for v in mine})), "judge")
        log_event(root, "judge_rewrite", examples=todo)
        res = gen_tests(root, only=owed, note=note(mine))
        lines += [text] + [("hidden test (code not shown)" if c["hidden"] else c["path"]) + ": " + c["checks"]
                           for c in res.get("checks", [])] + dry_run_lines(res)
        lines += [f"error: {res['error']}"] if res.get("error") else []
        out["gen_tests"] = {"ok": res.get("ok"), "written": res.get("written")}
    log_event(root, "judge", where="verify", **out)
    append_metric(root, "judge", tests=len(items), seconds=meta["seconds"], rewritten=len(todo))
    return {**out, "lines": lines}


def judge_batch(root: Path, batch: Path, failing: list[dict], info: dict, hidden_paths: list[str]) -> bool:
    items = [{"key": f"{f['path']}::{f['test']}", "path": f["path"], "test": f["test"], "hidden": f["hidden"], "ids": f["ids"],
              "source": read_text(batch / "staged" / f["path"][len("tests/"):]), "output": f["reason"], "old": False}
             for f in failing if not f["existing"]]
    if not items or info.get("judged", 0) >= REWRITES:
        return False
    verdicts, meta = ask(root, items, batch.parent / f"{batch.name}-judge{info.get('judged', 0) + 1}", hidden_paths)
    secrets = _secrets(items, examples_text(root, sorted({i for it in items for i in it["ids"]})))
    again: set = set()
    for v in verdicts:
        if v["verdict"] == "code_wrong":
            info["stand_by"][v["key"]] = f"independent checker: the code is wrong: {clean(v['why'], secrets, fallback(root, v))}"
        elif v["verdict"] == "test_wrong" and v["proved"] and all(rewrites(root, i) < REWRITES for i in v["ids"]):
            info.setdefault("judge", {})[v["key"]] = _finding(v)
            again |= set(v["ids"])
        else:
            info.setdefault("asks", []).append(say(root, v, secrets))
    if again:
        info["judged"] = info.get("judged", 0) + 1
        log_event(root, "judge_rewrite", examples=sorted(again), batch=batch.name)
    log_event(root, "judge", where="dry run", batch=batch.name, seconds=meta["seconds"],
              verdicts=[{k: v[k] for k in ("ids", "hidden", "verdict", "proved")} for v in verdicts])
    append_metric(root, "judge", tests=len(items), seconds=meta["seconds"], rewritten=len(again))
    return bool(again)
