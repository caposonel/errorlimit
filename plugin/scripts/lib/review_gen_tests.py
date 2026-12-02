from __future__ import annotations

import ast
import json
import re
import time
from pathlib import Path
from typing import Any

from lib import test_parsers as tp
from lib.brief import split_frontmatter
from lib.core import CliError, append_metric, atomic_write, load_config, load_state, log_event, read_json, read_text
from lib.plan import plan_sections
from lib.review_clients import extract_json, render_prompt, run_headless_agent, second_terminal_command
from lib.review_dry_run import SLOW_S, dry_run, review_batch, unbuilt_examples
from lib.retire import gen_tests_for, never_built
from lib.screen_check import writer_help
from lib.screens import screen_text
from lib.shell import has_console

ROUNDS = 2
HELPER_LIMIT = 100000

def _left_out(ids: list[str], examples: list[str]) -> str:
    return (f"left out: {', '.join(ids)}: approved in an earlier brief, never passed and without a test, so no test was "
            f"written (errorlimit cannot tell whether it was built). If it was built, {gen_tests_for(examples)}. To take "
            f"one out of force on the owner's word: `errorlimit brief retire --feature {ids[0]} --reason \"<the owner's words>\"`; to "
            "build one, open a brief for it.")


def _acceptance_examples(root: Path, brief_path: Path | None, open_brief: Any,
                         only: list[str] | None = None) -> tuple[str, list[str], list[str]]:
    lines, given = [], set()
    feats = read_json(root / "features.json", {}) or {}
    features = [f for f in feats.get("features", []) if isinstance(f, dict)] if isinstance(feats, dict) else []
    ids = {str(f.get("id")): [str(a.get("id")) for a in f.get("acceptance") or [] if isinstance(a, dict)] for f in features}
    left = [i for i in never_built(root, open_brief) if not set(only or []) & set(ids.get(i, []))]
    left_examples = [a for i in left for a in ids.get(i, [])]
    for feature in features:
        for acc in (feature.get("acceptance", []) or []) if str(feature.get("id")) not in left else []:
            if only and acc.get("id") not in only:
                continue
            given.add(acc.get("id"))
            tag = (" [negative example]" if acc.get("negative") else "") + (" (approved by owner)" if acc.get("approved_by_user") else "")
            lines.append(f"- {acc.get('id')}: given {acc.get('given')}; when {acc.get('when')}; then {acc.get('then')}{tag}")
    if only and set(only) - given:
        raise CliError(f"no test written: not an acceptance example in force in features.json: {', '.join(sorted(set(only) - given))}"
                       + (f". {_left_out(left, left_examples)}" if left else ""))
    if not lines and left:
        raise CliError("no test to write. " + _left_out(left, left_examples))
    if not lines:
        path = Path(brief_path or root / "BRIEF.md")
        text = path.read_text(encoding="utf-8-sig", errors="replace") if path.is_file() else ""
        if split_frontmatter(text)[0].get("status") == "superseded":
            raise CliError(f"no acceptance example is in force, and {path.name} holds a closed brief, whose text is "
                           "not read again; run /errorlimit:brief first")
        m = re.search(r"^##\s*Acceptance examples\s*$(.*?)(?=^##\s|\Z)", text, re.S | re.M)
        lines = [ln for ln in (m.group(1).strip().splitlines() if m else []) if ln.strip()]
    if not lines:
        raise CliError("no acceptance examples found in features.json or BRIEF.md; run /errorlimit:brief first")
    return "\n".join(lines), left, left_examples


def _detect_language(root: Path, cfg: dict) -> tuple[str, str, str]:
    tc = str(cfg.get("test_command") or "")
    if (root / "package.json").is_file() and not any(k in tc for k in ("pytest", "unittest")):
        fw = next((k for k in ("vitest", "jest", "mocha") if k in tc or k in (root / "package.json").read_text(encoding="utf-8-sig", errors="replace")), "jest")
        return ("typescript" if (root / "tsconfig.json").is_file() else "javascript"), fw, "no"
    if (root / "go.mod").is_file() and "go test" in tc:
        return "go", "go test", "no"
    if (root / "Cargo.toml").is_file() and "cargo" in tc:
        return "rust", "cargo test", "no"
    import importlib.util
    hyp = "yes" if importlib.util.find_spec("hypothesis") else "no"
    return "python", ("unittest" if "unittest" in tc and "pytest" not in tc else "pytest"), hyp


JS_SUFFIXES = (".js", ".jsx", ".mjs", ".ts", ".tsx")
_JS_EXPORT = re.compile(r"^export\s+(?:default\s+)?(?:(?:async\s+)?function\s*\*?\s*\w*\s*\([^)]*\)|class\s+\w+"
                        r"|(?:interface|type|enum)\s+\w+|(?:const|let|var)\s+\w+(?:\s*=\s*(?:async\s*)?\([^)]*\)\s*=>)?"
                        r"|\{[^}]*\}|\w+)", re.M)


def _public_signatures(root: Path, state: dict, limit: int = 8000) -> str:
    files = [root / p for p in state.get("allowlist") or [] if str(p).endswith((".py", *JS_SUFFIXES))]
    if not files:
        files = [p for p in root.rglob("*.py") if not any(part in ("tests", ".errorlimit", ".venv", "venv", "node_modules", "build", "dist")
                                                         or part.startswith(".") for part in p.relative_to(root).parts) and p.name != "setup.py"]
    out: list[str] = []
    for fp in sorted(files)[:40]:
        rel = fp.relative_to(root).as_posix()
        try:
            text = fp.read_text(encoding="utf-8-sig", errors="replace")
            tree = ast.parse(text) if fp.suffix == ".py" else None
        except (SyntaxError, OSError, ValueError):
            continue
        if tree is None:
            out += [f"{rel}: {' '.join(m.group(0).split())}" for m in _JS_EXPORT.finditer(text)]
        for node in tree.body if tree else []:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not node.name.startswith("_"):
                doc = (ast.get_docstring(node) or "").splitlines()[:1]
                out.append(f"{rel}: def {node.name}({ast.unparse(node.args)})" + (f"  # {doc[0]}" if doc else ""))
            elif isinstance(node, ast.ClassDef) and not node.name.startswith("_"):
                methods = [n.name for n in node.body if isinstance(n, ast.FunctionDef) and not n.name.startswith("_")]
                out.append(f"{rel}: class {node.name} (methods: {', '.join(methods) or 'none public'})")
        if sum(len(s) for s in out) > limit:
            break
    return "\n".join(out)[:limit] or "(no public signatures found; rely on the acceptance examples and the plan's interface)"


def _plan_interface(root: Path, state: dict, limit: int = 8000) -> str:
    files = plan_sections(read_text(root / "PLAN.approved.md")).get("Files", "").strip() if state.get("allowlist") else ""
    return files[:limit] or "(no approved plan in force)"


def _test_conventions(root: Path) -> str:
    tests = sorted(p for p in (root / "tests").glob("**/*") if p.is_file() and "hidden" not in p.parts and p.suffix in (".py", ".js", ".ts")
                   and tp.scan_test_file(p))
    if not tests:
        return "(no visible tests yet; use the framework's plain conventions)"
    sample = tests[0].read_text(encoding="utf-8-sig", errors="replace").splitlines()[:30]
    return "files: " + ", ".join(str(p.relative_to(root)) for p in tests[:10]) + f"\nexcerpt of {tests[0].relative_to(root)}:\n" + "\n".join(sample)


def _helpers(base: Path) -> str:
    shown, left, size = [], [], 0
    for p in sorted(base.rglob("*")) if base.is_dir() else []:
        rel = p.relative_to(base)
        if (not p.is_file() or p.suffix not in tp.TEST_FILE_SUFFIXES or rel.parts[0] == "hidden" or tp.scan_test_file(p)
                or any(x.startswith(".") or x in ("__pycache__", "node_modules") for x in rel.parts)):
            continue
        text = p.read_text(encoding="utf-8-sig", errors="replace")
        if "\x00" in text:
            continue
        if size + len(text) > HELPER_LIMIT:
            left.append(f"tests/{rel.as_posix()}")
            continue
        size += len(text)
        shown.append(f"### tests/{rel.as_posix()}\n```\n{text.rstrip()}\n```")
    left_out = [f"Not shown (over the {HELPER_LIMIT} characters given to helpers): {', '.join(left)}"] * bool(left)
    return "\n\n".join(shown + left_out) or "(none)"


def _safe_rel(path: str, hidden: bool) -> str | None:
    p = str(path or "").replace("\\", "/").lstrip("./")
    if not p or p.startswith("/") or ".." in p.split("/"):
        return None
    name = p.rsplit("/", 1)[-1]
    if hidden:
        return p if p.startswith("tests/hidden/") else f"tests/hidden/{name}"
    if p.startswith("tests/") and "/hidden/" not in p and not p.startswith("tests/hidden/"):
        return p
    return f"tests/{name}"


def _refusal(root: Path, text: str, hidden: bool, target: Path) -> str | None:
    if not hidden and re.search(r"tests[./\\]hidden", text):
        return "visible test imports from tests/hidden"
    here = re.escape(root.resolve().as_posix().lower())
    if re.search(rf"(?<![\w./-]){here}(?![\w.-])", text.replace("\\\\", "/").replace("\\", "/").lower()):
        return ("names this project's own folder; a test creates its data in a temporary folder and never opens "
                "the project's files")
    if target.is_file():
        new = target.with_name("new-" + target.name)
        atomic_write(new, text)
        lost = {i for t in tp.scan_test_file(target) for i in t["ids"]} - {i for t in tp.scan_test_file(new) for i in t["ids"]}
        new.unlink()
        if lost:
            return f"the repair has no test left for {', '.join(sorted(lost))}; every example a file covered keeps a test"
    return None


def _take(root: Path, batch: Path, info: dict, data: Any) -> None:
    for item in (data.get("files") if isinstance(data, dict) else data) or []:
        if not isinstance(item, dict) or not isinstance(item.get("content"), str):
            continue
        hidden = bool(item.get("hidden"))
        rel = _safe_rel(str(item.get("path", "")), hidden)
        text = item["content"] if item["content"].endswith("\n") else item["content"] + "\n"
        target = batch / "staged" / (rel or "tests/")[len("tests/"):]
        why = "unsafe path" if rel is None else _refusal(root, text, hidden, target)
        if why:
            info["refused"][rel or str(item.get("path"))] = why
            continue
        atomic_write(target, text)
        info["refused"].pop(rel, None)
        info["checks"] = [c for c in info["checks"] if c["path"] != rel] + [
            {"path": rel, "hidden": hidden, "checks": str(item.get("checks") or "(no description given)")}]
    for claim in (data.get("stand_by") if isinstance(data, dict) else None) or []:
        if isinstance(claim, dict) and claim.get("path") and claim.get("test"):
            path = str(claim["path"]).replace("\\", "/").lstrip("./")
            info["stand_by"][f"{path}::{claim['test']}"] = " ".join(str(claim.get("why") or "").split())[:300]


def _shown(test: dict, key: str, value: str) -> dict:
    if test["hidden"]:
        return {"hidden": True, "examples": test["ids"], **({"why": value} if key == "why" else {})}
    return {"test": f"{test['path']}::{test['test']}", "examples": test["ids"], key: value}


def _settle(root: Path, cfg: dict, state: dict, batch: Path, data: Any, ask: Any, gone: Any) -> dict:
    from lib.verify import promote_tests
    info = read_json(batch / "batch.json", None) or {"round": 0, "stand_by": {}, "refused": {}, "checks": []}
    out: dict[str, Any] = {}
    _take(root, batch, info, data)
    skip = unbuilt_examples(root, state)
    run: dict[str, Any] = {"tests": 0, "unbuilt": 0, "failures": [], "note": "", "already": [], "shared": []}
    failing: list = []
    while not gone():
        run = dry_run(root, cfg, batch / "staged", skip)
        failing = [f for f in run["failures"] if f["existing"] or f"{f['path']}::{f['test']}" not in info["stand_by"]]
        if not (failing or info["refused"]):
            break
        if info["round"] >= ROUNDS + info.get("judged", 0):
            from lib.judge import judge_batch
            again = not info["refused"] and judge_batch(root, batch, failing, info, cfg.get("hidden_test_paths") or ["tests/hidden"])
            failing = [f for f in failing if f["existing"] or f"{f['path']}::{f['test']}" not in info["stand_by"]]
            if not (again and failing):
                break
        info["round"] += 1
        asked = batch.parent / f"{batch.name}-r{info['round']}"
        prompt = render_prompt(
            "test_repair", TASK=(batch / "prompt.md").read_text(encoding="utf-8"), ROUND=info["round"], ROUNDS=ROUNDS,
            FILES="\n\n".join(f"### {p} (accepted earlier: read only)\n```\n{(root / p).read_text(encoding='utf-8-sig')}```"
                              if old else f"### {p}\n```\n{(batch / 'staged' / p[len('tests/'):]).read_text(encoding='utf-8')}```"
                              for p, old in sorted({(f["path"], f["existing"]) for f in failing})) or "(none)",
            FAILURES="\n".join([f"- {f['path']}::{f['test']}" + " (accepted earlier; it passes without your files)" * f["existing"]
                                + f": {f['reason'] or 'the test runner gave no message'}"
                                + (f"\n  an independent checker found this test wrong: {why}"
                                   if (why := (info.get("judge") or {}).get(f"{f['path']}::{f['test']}")) else "")
                                for f in failing]
                               + [f"- {p}: refused: {why}" for p, why in info["refused"].items()]),
            HELPERS=_helpers(batch / "staged"))
        atomic_write(asked / "prompt.md", prompt)
        atomic_write(asked / "repair.json", json.dumps({"batch": batch.name, "round": info["round"]}))
        atomic_write(batch / "batch.json", json.dumps(info))
        res = ask(prompt)
        atomic_write(asked / "response.txt", res.get("text") or "")
        if not res["ok"]:
            out["error"] = res["error"]
            if res["nested_supported"]:
                info["round"] -= 1
                break
            return {**out, "nested_supported": False,
                    "waits": f"repair round {info['round']} of {ROUNDS}: {len(failing)} failing test(s) and "
                             f"{len(info['refused'])} refused file(s) go back to the test writer; nothing is promoted yet",
                    "command": second_terminal_command("test-writer", asked / "prompt.md", asked / "response.json", root, 25),
                    "next": f"then run: errorlimit gen-tests --from-response {asked / 'response.json'}"}
        _take(root, batch, info, res["json"])
    held = bool(failing) or bool(run.get("broke")) or gone()
    check = review_batch(root, batch / "staged", batch / "helper-review.json") if run["shared"] and info["checks"] and not held else None
    stopped = gone()
    held = held or stopped
    promotion = {"promoted": [], "note": "nothing to promote"}
    if info["checks"] and not held and not (check and check["proved"]):
        promotion = promote_tests(root, batch / "staged", writer=True)
    info["done"] = "held" if held or (check and check["proved"]) else "promoted"
    atomic_write(batch / "batch.json", json.dumps(info))
    stood = [f for f in run["failures"] if f not in failing]
    landed = {*promotion["promoted"], *promotion.get("hidden", [])}
    checks = [c for c in info["checks"] if c["path"] in landed]
    out.update(written=[c["path"] for c in checks], checks=checks, not_promoted=promotion.get("rejected", []),
               helpers_changed=promotion.get("replaced", []),
               helper_review={**check, "batch": str(batch / "staged")} if check else None,
               rejected=[{"path": p, "reason": why} for p, why in info["refused"].items()], promotion=promotion,
               staging=str(batch / "staged"),
               dry_run={"tests": run["tests"], "unbuilt": run["unbuilt"], "rounds": info["round"], "note": run["note"],
                        "untimed": run.get("untimed", 0),
                        "held": held, "stopped": stopped, "unrun": bool(run.get("broke")), "unanswered": out.get("error"),
                        "failing": [_shown(f, "reason", f["reason"]) for f in failing],
                        "stood_by": [_shown(f, "why", info["stand_by"][f"{f['path']}::{f['test']}"]) for f in stood],
                        "already_failing": [_shown(f, "reason", f["reason"]) for f in run["already"]],
                        "asks": info.get("asks") or [],
                        "batch": str(batch / "staged") if held else None, "cleanup": run.get("cleanup")})
    return out


def dry_run_lines(res: dict) -> list[str]:
    ran = res.get("writer") or {"runs": 0}
    lines = [f"test writer: {ran['runs']} run(s), {ran['seconds']} s in all (limit for one run: {ran['limit']} s; "
             "`--timeout` changes it)"] * bool(ran["runs"])
    lines += [res["screens"]] if res.get("screens") else []
    lines += [_left_out(res["left_out"], res.get("left_examples") or [])] if res.get("left_out") else []
    lines += [f"refused: {r['path']}: {r['reason']}" for r in res.get("rejected") or []]
    refused = res.get("not_promoted") or []
    lines += [f"not promoted: {'a hidden test file' if r.startswith('hidden/') else 'tests/' + r.split(': ', 1)[0]}: "
              f"{r.split(': ', 1)[-1]}" for r in refused]
    lines += ["  to replace the tests of an example: `errorlimit brief retire --example <id> --reason \"<the owner's "
              "words>\"`, then `errorlimit gen-tests`"] * bool(refused)
    dry = res.get("dry_run")
    if not dry:
        return lines + ([res["waits"]] if res.get("waits") else [])

    def name(test: dict) -> str:
        return test.get("test") or "the hidden test for " + (", ".join(test["examples"]) or "no marked example")
    if dry["note"]:
        lines.append(f"dry run: not run ({dry['note']})" + "; the tests were promoted unchecked" * (not dry["held"]))
    elif dry["tests"] or not dry.get("stopped"):
        lines.append(f"dry run: {dry['tests']} tests run against the code in a scratch copy"
                     + (f", {dry['unbuilt']} not run (nothing is built for their examples yet: `verify` has not run in "
                        "this brief)" if dry["unbuilt"] else "")
                     + (f", {dry['rounds']} repair round(s) with the test writer" if dry["rounds"] else "")
                     + (f"; {dry['untimed']} file(s) not timed (the runner wrote no time per test, so a test over "
                        f"{SLOW_S:g} s was not caught)" if dry.get("untimed") else ""))
    lines += [f"helper changed: {p}, a file the tests share; every test was run with the new version before it went in"
              for p in res.get("helpers_changed") or []]
    lines += [f"failing before this batch too, so not held against it: {', '.join(name(t) for t in dry['already_failing'])}"] * bool(
        dry.get("already_failing"))
    lines += [f"stood by: {name(t)}: " + (t["why"] if t["why"].startswith("independent checker") else
                                         f"the test writer says the code breaks the example: {t['why']}") for t in dry["stood_by"]]
    lines += [f"independent checker: {a}" for a in dry.get("asks") or []]
    check = res.get("helper_review")
    if check:
        lines.append(f"helper review: {', '.join(check['ran'])} read this batch in a copy of the project" if check["ran"] else
                     f"helper review: not run ({check['error']}); the batch went in unreviewed: run `errorlimit review` to check it")
        lines += [f"reviewer note ({'proved' if n['proved'] else 'not proved'}): {n['location']}: {n['claim']}" for n in check["notes"]]
        if check["proved"]:
            lines.append("not promoted: a reviewer proved a problem in this batch, so nothing of it went into tests/ "
                         f"(kept in {check['batch']}). Run `errorlimit gen-tests` again.")
            lines += [f"  proved: {p['location']}: {p['claim']}" for p in check["proved"]]
        lines += [check["cleanup"]] if check.get("cleanup") else []
    if dry.get("stopped"):
        lines.append("not promoted: the shell that started this run has ended (its task was stopped or its window "
                     f"closed), so nothing of this batch went into tests/ (kept in {dry['batch']}). Run `errorlimit "
                     "gen-tests` again.")
    elif dry.get("unrun"):
        lines.append("not promoted: the tests could not be run, so nothing of this batch went into tests/ (kept in "
                     f"{dry['batch']}). `errorlimit verify` shows whether the test command runs here; then run "
                     "`errorlimit gen-tests` again.")
    elif dry["held"]:
        why = (f"the test writer gave no answer in the repair round ({dry['unanswered']})" if dry.get("unanswered")
               else "the test writer does not stand by them")
        lines.append(f"not promoted: {len(dry['failing'])} test(s) still fail and {why}, "
                     f"so nothing of this batch went into tests/ (kept in {dry['batch']}). Run `errorlimit gen-tests` again.")
        lines += [f"  failing: {name(t)}" + (f": {t['reason']}" if t.get("reason") else "") for t in dry["failing"]]
    return lines + ([dry["cleanup"]] if dry.get("cleanup") else [])


def gen_tests(root: Path, brief_path: Path | None = None, from_response: Path | None = None, timeout_s: int = 2700,
              only: list[str] | None = None, note: str = "") -> dict:
    root = Path(root)
    if only and from_response:
        raise CliError("--example starts a new run of the test writer and --from-response reads the answer of a run "
                       "already started; use one of them")
    answer = Path(from_response).resolve() if from_response else None
    if answer and not (answer.parent.parent == (root / ".errorlimit" / "review").resolve() and answer.parent.name.startswith("gen-tests-")):
        raise CliError(f"{from_response} is not inside .errorlimit/review/gen-tests-<time>/, the run folder `gen-tests` "
                       "names for the test writer's answer; an answer file from anywhere else is not read (the agent "
                       "may not write there, so the answer is the test writer's). Run `errorlimit gen-tests` and the "
                       "command it prints.")
    cfg, state = load_config(root), load_state(root)
    console = has_console()
    language, framework, hyp = _detect_language(root, cfg)
    review = root / ".errorlimit" / "review"
    repair = read_json(answer.parent / "repair.json", None) if answer else None
    left: list[str] = []
    left_examples: list[str] = []
    seen = None
    if isinstance(repair, dict):
        run_dir, batch = answer.parent, review / str(repair.get("batch"))
        waits = read_json(batch / "batch.json", None) or {}
        if waits.get("done") or waits.get("round") != repair.get("round"):
            raise CliError(f"{from_response} answers a repair round its batch no longer waits for; run `errorlimit gen-tests` again.")
    else:
        examples, left, left_examples = _acceptance_examples(root, brief_path, state.get("brief_id"), only)
        screens, seen = screen_text(root)
        prompt = render_prompt("test_writer", LANGUAGE=language, FRAMEWORK=framework, TEST_COMMAND=cfg.get("test_command") or "(none)",
                               HYPOTHESIS=hyp, TEST_CONVENTIONS=_test_conventions(root), HELPERS=_helpers(root / "tests"),
                               SIGNATURES=_public_signatures(root, state),
                               PLAN=_plan_interface(root, state), SCREENS=screens,
                               SCREEN_CHECKS=writer_help(root, language), ACCEPTANCE=examples) + (f"\n\n{note}\n" if note else "")
        stamp, n = f"gen-tests-{time.strftime('%Y%m%d-%H%M%S')}", 1
        while (review / (name := stamp if n == 1 else f"{stamp}.{n}")).exists():
            n += 1
        run_dir = batch = review / name
        atomic_write(run_dir / "prompt.md", prompt)
    out: dict[str, Any] = {"ok": False, "run_dir": str(run_dir), "prompt_path": str(run_dir / "prompt.md"), "language": language,
                           "framework": framework, "nested_supported": True, "command": None, "written": [], "checks": [], "hidden_count": 0,
                           "writer": {"runs": 0, "seconds": 0, "limit": timeout_s}, "left_out": left,
                           "left_examples": left_examples, "screens": seen}

    def ask(text: str) -> dict:
        start = time.monotonic()
        res = run_headless_agent("test-writer", text, root, timeout_s, max_turns=25)
        out["writer"].update(runs=out["writer"]["runs"] + 1, seconds=out["writer"]["seconds"] + round(time.monotonic() - start))
        return res
    if from_response:
        data = read_json(answer, None)
        if isinstance(data, dict) and isinstance(data.get("result"), str):
            data = extract_json(data["result"])
        atomic_write(run_dir / "response.txt", json.dumps(data, ensure_ascii=False))
    else:
        res = ask(prompt)
        atomic_write(run_dir / "response.txt", res.get("text") or "")
        if not res["ok"]:
            out.update(error=res["error"], nested_supported=res["nested_supported"])
            if not res["nested_supported"]:
                out["command"] = second_terminal_command("test-writer", run_dir / "prompt.md", run_dir / "response.json", root, 25)
                out["next"] = f"then run: errorlimit gen-tests --from-response {run_dir / 'response.json'}"
            return out
        data = res["json"]
    files = data.get("files") if isinstance(data, dict) else data
    if not repair and (not isinstance(files, list) or not files):
        out["error"] = "test-writer returned no files"
        return out
    out.update(_settle(root, cfg, state, batch, data, ask, lambda: console and not has_console()))
    if "dry_run" not in out:
        return out
    out["hidden_count"] = sum(1 for c in out["checks"] if c["hidden"])
    out["ok"] = bool(out["written"])
    dry = out["dry_run"]
    append_metric(root, "gen_tests", files=len(out["written"]), hidden=out["hidden_count"], rejected=len(out["rejected"]), run_dir=str(run_dir),
                  rounds=dry["rounds"], held=dry["held"], stood_by=len(dry["stood_by"]),
                  helper_review={"ran": check["ran"], "proved": len(check["proved"]), "notes": len(check["notes"])}
                  if (check := out.get("helper_review")) else None)
    log_event(root, "gen_tests", files=out["written"], hidden=out["hidden_count"], held=dry["held"], stood_by=len(dry["stood_by"]),
              stopped=dry["stopped"], unrun=dry["unrun"])
    return out


