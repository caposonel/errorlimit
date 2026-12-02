from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable

from lib import test_parsers as tp
from lib.core import (LOG_FILE, STATE_DIR, CliError, _append_jsonl, append_ledger, git, load_features, load_state, log_event,
                      now_iso, output, read_json, read_text, save_features, sha256_file)
from lib.report import load_jsonl

RETIRED = "retired"
def gen_tests_for(ids: list[str]) -> str:
    return (f"`errorlimit gen-tests {' '.join(f'--example {i}' for i in ids)}` writes "
            + ("one" if len(ids) == 1 else "them"))


def move_to_retired(root: Path, features: dict, gone: list, **record: Any) -> None:
    features["features"] = [f for f in features["features"] if f not in gone]
    features.setdefault("retired", []).extend({**f, "retired": {"at": now_iso(), **record}} for f in gone)
    for f in gone:
        log_event(root, "feature_retired", feature=f.get("id"), brief_id=f.get("brief_id"), **record)


def retire_unbuilt(root: Path, features: dict, current: str, reason: str) -> str:
    built: dict[Any, bool] = {}
    open_brief = None
    for rec in load_jsonl(root / STATE_DIR / LOG_FILE):
        if rec.get("kind") == "brief" and rec.get("action") == "begin":
            open_brief = rec.get("brief_id")
            built.setdefault(open_brief, False)
        elif rec.get("kind") == "phase" and rec.get("to") in ("build", "verify", "review", "accept") and open_brief:
            built[open_brief] = True
    gone = [f for f in features["features"] if isinstance(f, dict) and f.get("passes") is not True
            and f.get("brief_id") != current and built.get(f.get("brief_id")) is False]
    if not gone:
        return ""
    move_to_retired(root, features, gone, reason=reason, replaced_by=current)
    return (f"retired {', '.join(str(f.get('id')) for f in gone)}: brief "
            f"{', '.join(sorted({str(f.get('brief_id')) for f in gone}))} was replaced by {current} before its build "
            "began (kept under `retired` in features.json)")


def _bases(root: Path) -> list[tuple[str, Path, list[Path]]]:
    from lib import verify
    cfg = verify._config(root)
    return [(kind, root / base, [root / s for s in skip])
            for kind, bases, skip in (("visible", cfg["test_paths"], cfg["hidden_test_paths"]), ("hidden", cfg["hidden_test_paths"], []))
            for base in bases]


def _test_files(root: Path) -> list[tuple[str, Path, set]]:
    return [(kind, path, {i for t in tp.scan_test_file(path) for i in t["ids"]})
            for kind, base, skip in _bases(root) for path in tp.find_test_files(base, skip)]


def _helpers(root: Path, tests: set) -> list[tuple[str, Path, set]]:
    out = []
    for kind, base, skip in _bases(root):
        for p in sorted(base.rglob("*")) if base.is_dir() else []:
            if (p.is_file() and p.suffix in tp.TEST_FILE_SUFFIXES and p not in tests and not any(s == p or s in p.parents for s in skip)
                    and not any(x.startswith(".") or x in ("__pycache__", "node_modules") for x in p.relative_to(base).parts)):
                head = [ln for ln in read_text(p).splitlines()[:5] if "acceptance:" in ln.lower()]
                out.append((kind, p, tp.ids_in("\n".join(head))))
    return out


def move_tests(root: Path, folder: Any, targeted: Callable[[str], bool]) -> tuple[list[str], int, list[str], str]:
    moved: dict[str, list[str]] = {"visible": [], "hidden": []}
    shared, covered = set(), set()
    tests = _test_files(root)
    gone = {path for _, path, ids in tests if any(targeted(i) for i in ids)}
    helpers = _helpers(root, {path for _, path, _ in tests})
    texts = {p: read_text(p) for _, p, _ in tests + helpers if p not in gone}
    gone |= {p for _, p, ids in helpers if any(targeted(i) for i in ids)
             and not any(re.search(rf"[/.]{re.escape(p.stem)}\b", t) for q, t in texts.items() if q != p)}
    for kind, path, ids in tests + [(kind, p, set()) for kind, p, _ in helpers]:
        if path not in gone:
            covered |= ids
            continue
        rel = path.relative_to(root).as_posix()
        dest = root / STATE_DIR / "retired" / str(folder) / (rel + ".retired")
        if not _append_jsonl(root / STATE_DIR / "promotions.jsonl", {"path": rel, "sha256": RETIRED, "at": now_iso(),
                                                                     "to": dest.relative_to(root).as_posix()}):
            raise CliError(f"{STATE_DIR}/promotions.jsonl could not be written, so {rel} was left in place; "
                           "run the same command again.")
        dest.parent.mkdir(parents=True, exist_ok=True)
        path.replace(dest)
        moved[kind].append(rel)
        shared |= {i for i in ids if not targeted(i)}
    hidden, lost = len(moved["hidden"]), sorted(shared - covered)
    what = moved["visible"] + ([f"{hidden} hidden test file{'' if hidden == 1 else 's'}"] if hidden else [])
    text = f"moved to {STATE_DIR}/retired/{folder}/: {', '.join(what)}" if what else "no test file carried it"
    return moved["visible"], hidden, lost, text


def retire_rejected(root: Path, brief_id: Any, reason: str) -> str:
    features = load_features(root)
    gone = [f for f in features["features"] if isinstance(f, dict) and brief_id and f.get("brief_id") == brief_id]
    if not gone:
        return ""
    mine = tuple(f"{f.get('id')}-" for f in gone)
    visible, hidden, lost, text = move_tests(root, brief_id, lambda i: i.startswith(mine))
    move_to_retired(root, features, gone, reason=reason, verdict="reject", tests=visible, hidden_tests=hidden,
                    needs_test=lost)
    save_features(root, features)
    return (f"retired {', '.join(str(f.get('id')) for f in gone)}: the owner rejected brief {brief_id}; {text}"
            + (f"; a moved file also tested {', '.join(lost)}, which has no test now: {gen_tests_for(lost)}" if lost else ""))


UNPASSED = {"passes": False, "evidence": None, "verified_by": None, "verified_at": None}


def _examples(features: dict) -> dict[str, tuple[dict, dict]]:
    return {a["id"]: (f, a) for f in features["features"] if isinstance(f, dict)
            for a in f.get("acceptance") or [] if isinstance(a, dict) and a.get("id")}


def replaced_examples(root: Path, ids: list[str]) -> tuple[list[str], list[str]]:
    active = _examples(load_features(root))
    return ([f"Replaces names {i}, which is not an acceptance example in force (see features.json)" for i in ids if i not in active],
            [f"replaces {i}, approved earlier: given {a.get('given')}; when {a.get('when')}; then {a.get('then')}"
             for i in ids if i in active for a in [active[i][1]]])


def replace_examples(root: Path, features: dict, brief_id: str, ids: list[str], reason: str, asked: bool = True) -> str:
    active = _examples(features)
    visible, hidden, lost, text = move_tests(root, brief_id, lambda i: i in ids)
    lost = [i for i in lost if i in active]
    record = {"at": now_iso(), "reason": reason, "brief": brief_id, "tests": visible, "hidden_tests": hidden,
              "needs_test": lost}
    for i in ids:
        feature, example = active[i]
        feature["acceptance"].remove(example)
        features.setdefault("retired", []).append({**example, "feature": feature.get("id"), "retired": record})
    for i in (*ids, *lost):
        active[i][0].update(UNPASSED)
    log_event(root, "examples_replaced", examples=ids, **record)
    emptied = [f for f in features["features"] if any(active[i][0] is f for i in ids) and not f["acceptance"]]
    move_to_retired(root, features, emptied, reason=reason, replaced_by=brief_id)
    how = " on the owner's approval" if asked else ", shown to the owner"
    return (f"replaced {', '.join(ids)}{how}; {text}"
            + (f"; {', '.join(lost)} stay{'s' if len(lost) == 1 else ''} in force without a test: {gen_tests_for(lost)}" if lost else "")
            + (f"; {', '.join(str(f.get('id')) for f in emptied)} had no other example and retired whole" if emptied else ""))


def _owed(features: dict) -> set:
    return {i for r in features.get("retired") or [] if isinstance(r, dict)
            for i in (r.get("retired") or {}).get("needs_test") or []}


def untested(root: Path) -> list[str]:
    features = load_features(root)
    owed = _owed(features) & set(_examples(features))
    have = {i for _, _, ids in _test_files(root) for i in ids} if owed else set()
    ids = sorted(owed - have)
    one = len(ids) == 1
    return [f"{', '.join(ids)} {'has' if one else 'have'} had no test since {'its' if one else 'their'} tests were "
            f"retired; {gen_tests_for(ids)}"] if ids else []


def _passed_once(root: Path) -> set:
    records = (read_json(p, None) for p in (root / STATE_DIR / "verify").glob("*.json"))
    return {str(i) for rec in records if isinstance(rec, dict) for i in (rec.get("features") or {}).get("passed") or []}


def never_built(root: Path, open_brief: Any) -> list[str]:
    features = load_features(root)
    known = _owed(features) | {i for _, _, ids in _test_files(root) for i in ids}
    passed = _passed_once(root)
    return [str(f.get("id")) for f in features["features"]
            if isinstance(f, dict) and f.get("brief_id") and f.get("brief_id") != open_brief
            and f.get("passes") is not True and str(f.get("id")) not in passed
            and not known & {a.get("id") for a in f.get("acceptance") or [] if isinstance(a, dict)}]


def retired_in(root: Path, brief_id: Any) -> str:
    ids = [str(r.get("id")) for r in load_features(root).get("retired") or []
           if isinstance(r, dict) and brief_id and (r.get("retired") or {}).get("brief") == brief_id]
    return f"retired on the owner's word in this brief: {', '.join(ids)}" if ids else ""


def retire_example_tests(root: Path, ids: list[str], reason: str, by: str = "owner") -> tuple[str, list[str]]:
    features = load_features(root)
    active = _examples(features)
    unknown = [i for i in ids if i not in active]
    if unknown:
        raise CliError(f"{', '.join(unknown)}: not an acceptance example in force (see features.json)")
    brief_id = load_state(root).get("brief_id")
    visible, hidden, lost, text = move_tests(root, brief_id or "no-brief", lambda i: i in ids)
    if not visible and not hidden:
        return "", []
    owed = sorted(i for i in {*ids, *lost} if i in active)
    for i in owed:
        active[i][0].update(UNPASSED)
    record = {"at": now_iso(), "reason": reason, "brief": brief_id, "tests": visible, "hidden_tests": hidden,
              "needs_test": owed, "by": by}
    features.setdefault("retired", []).extend({"id": i, "feature": active[i][0].get("id"), "retired": record} for i in ids)
    save_features(root, features)
    log_event(root, "tests_retired", examples=ids, **record)
    who = "the owner's word" if by == "owner" else "the independent checker's finding"
    return (f"retired the tests of {', '.join(ids)} on {who}; {text}; verify lists it as not checked until "
            f"{', '.join(owed)} {'has' if len(owed) == 1 else 'have'} a test again: {gen_tests_for(owed)}"), owed


def _retire_features(root: Path, ids: list[str], reason: str) -> str:
    features = load_features(root)
    by_id = {str(f.get("id")): f for f in features["features"] if isinstance(f, dict)}
    brief_id = load_state(root).get("brief_id")
    passed = _passed_once(root)
    for i in ids:
        if i not in by_id:
            raise CliError(f"{i}: not a feature in force (see features.json)")
        if brief_id and by_id[i].get("brief_id") == brief_id:
            raise CliError(f"{i} belongs to the open brief; `errorlimit accept --verdict reject --reason \"...\"` "
                           "takes that round out of force")
        if by_id[i].get("passes") is True or i in passed:
            raise CliError(f"{i} has passed verification, so it is not retired by name; a brief with a `Replaces` "
                           "section takes back its examples on the owner's approval")
    active = _examples(features)
    mine = tuple(f"{i}-" for i in ids)
    visible, hidden, lost, text = move_tests(root, brief_id or "no-brief", lambda i: i.startswith(mine))
    lost = [i for i in lost if i in active]
    for i in lost:
        active[i][0].update(UNPASSED)
    move_to_retired(root, features, [by_id[i] for i in ids], reason=reason, brief=brief_id, tests=visible,
                    hidden_tests=hidden, needs_test=lost)
    save_features(root, features)
    return (f"retired {', '.join(ids)} on the owner's word (never passed, not of the open brief; kept under `retired` "
            f"in features.json); {text}"
            + (f"; a moved file also tested {', '.join(lost)}, which has no test now: {gen_tests_for(lost)}" if lost else ""))


def brief_retire(root: Path, args: Any) -> int:
    from lib.brief import split_frontmatter
    reason = str(getattr(args, "reason", None) or "").strip()
    if not reason:
        raise CliError("`brief retire` requires --reason: the owner's words, logged")
    ids = list(dict.fromkeys(getattr(args, "example", None) or []))
    named = list(dict.fromkeys(getattr(args, "feature", None) or []))
    if ids and named:
        raise CliError("`brief retire` takes --feature or --example, not both")
    if named:
        retired, nothing = _retire_features(root, named, reason), ""
    elif ids:
        retired = retire_example_tests(root, ids, reason)[0]
        nothing = f"nothing to retire: no test file carries {', '.join(ids)}"
    else:
        fm, _ = split_frontmatter(read_text(root / "BRIEF.md"))
        if fm.get("status") != "approved" or not fm.get("brief_id"):
            raise CliError("no approved BRIEF.md, so no brief has been replaced; nothing to retire")
        features = load_features(root)
        retired = retire_unbuilt(root, features, fm["brief_id"], reason)
        if retired:
            save_features(root, features)
        nothing = "nothing to retire: no feature is left from a brief that was replaced before its build"
    if retired:
        append_ledger(root, str(load_state(root).get("phase")), f"{retired}; reason: {reason}")
    output(args, {"ok": True, "retired": retired}, retired or nothing)
    return 0


def undo_promotion(root: Path, at: str, reason: str) -> list[str]:
    from lib.emails import recycle
    if not reason:
        raise CliError("`promote-tests --undo` requires --reason: why this promotion comes back out, logged")
    journal = root / STATE_DIR / "promotions.jsonl"
    recs = [r for r in load_jsonl(journal) if isinstance(r, dict) and r.get("path")]
    runs: dict[str, list[int]] = {}
    for n, r in enumerate(recs):
        if r.get("sha256") != RETIRED and "undone" not in r and Path(str(r.get("from") or "")).is_absolute():
            runs.setdefault(str(r.get("at")), []).append(n)
    at = max(runs) if at == "last" and runs else at
    if at not in runs:
        known = "; ".join(f"{t} ({len(v)} file{'' if len(v) == 1 else 's'})" for t, v in sorted(runs.items())[-5:])
        raise CliError(f"{at}: not a promotion recorded in {STATE_DIR}/promotions.jsonl. Latest: {known or 'none'}")
    lines, ids, done = [], set(), 0
    for n in runs[at]:
        rel = str(recs[n]["path"])
        path, now = root / rel, sha256_file(root / rel)
        why = ("promoted, retired or accepted again since" if any(r["path"] == rel for r in recs[n + 1:])
               else "already gone" if now is None
               else "changed since it was promoted" if now != recs[n].get("sha256") else "")
        if why:
            lines.append(f"left: {rel}: {why}")
            continue
        head = git(root, "rev-parse", "--verify", "-q", f"HEAD:{rel}").stdout.strip()
        was_retired = [r.get("sha256") for r in recs[:n] if r["path"] == rel][-1:] == [RETIRED]
        restore = bool(head) and not was_retired and head != git(root, "hash-object", "--", rel).stdout.strip()
        found = {i for t in tp.scan_test_file(path) for i in t["ids"]}
        if not recycle([path]):
            lines.append(f"left: {rel}: it could not be sent to the Recycle Bin")
            continue
        if restore and git(root, "checkout", "HEAD", "--", rel).returncode != 0:
            raise CliError(f"{rel} is in the Recycle Bin but its committed version could not be restored; run "
                           f"`git checkout HEAD -- {rel}`")
        if not _append_jsonl(journal, {"path": rel, "sha256": sha256_file(path) or RETIRED, "at": now_iso(), "undone": at}):
            raise CliError(f"{STATE_DIR}/promotions.jsonl could not be written after {rel} went to the Recycle Bin; "
                           "the Stop check will name it until the owner accepts it")
        ids |= found
        done += 1
        lines.append(f"restored to its committed version: {rel} (the promoted copy is in the Recycle Bin)" if restore
                     else f"removed: {rel} (in the Recycle Bin)")
    if not done:
        return lines
    features = load_features(root)
    active = _examples(features)
    owed = sorted((ids & set(active)) - {i for _, _, have in _test_files(root) for i in have})
    record = {"at": now_iso(), "reason": reason, "undone": at, "needs_test": owed}
    for i in owed:
        active[i][0].update(UNPASSED)
    features.setdefault("retired", []).extend({"id": i, "feature": active[i][0].get("id"), "retired": record} for i in owed)
    if owed:
        save_features(root, features)
        lines.append(f"no test is left for {', '.join(owed)}, so verify lists it as not checked until there is one: {gen_tests_for(owed)}")
    log_event(root, "promotion_undone", promotion=at, reason=reason, files=lines, needs_test=owed)
    append_ledger(root, str(load_state(root).get("phase")),
                  f"promotion {at} undone: {done} file(s) taken out, {len(runs[at]) - done} left; reason: {reason}")
    return lines
