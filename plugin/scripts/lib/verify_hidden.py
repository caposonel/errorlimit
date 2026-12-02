from __future__ import annotations

from pathlib import Path

from lib.review_clients import extract_json



def test_checks(root: Path) -> dict:
    out: dict[str, str] = {}
    for answer in sorted((Path(root) / ".errorlimit" / "review").glob("gen-tests-*/response.txt")):
        data = extract_json(answer.read_text(encoding="utf-8-sig", errors="replace"))
        for item in (data.get("files") if isinstance(data, dict) else data) or []:
            if isinstance(item, dict) and item.get("hidden") and item.get("checks") and item.get("path"):
                out[_name(str(item["path"]))] = " ".join(str(item["checks"]).split())[:300]
    return out


def _name(path: str) -> str:
    return path.replace("\\", "/").rsplit("/", 1)[-1]


def _hidden(test_id: str, hidden_paths: list) -> bool:
    return any(test_id == p.rstrip("/") or test_id.startswith(p.rstrip("/") + "/") for p in hidden_paths)


def describe(counts: dict, acc: dict, failures: list, hidden_paths: list, root: Path) -> None:
    hidden = counts.get("hidden") or {}
    aids = sorted(aid for aid, slot in acc.items() if any(_hidden(t, hidden_paths) for t in slot.get("failed", [])))
    by_file: dict[str, set] = {}
    for aid in aids:
        for t in acc[aid]["failed"]:
            if _hidden(t, hidden_paths):
                by_file.setdefault(_name(t.split("::")[0]), set()).add(aid)
    checks = test_checks(root) if by_file else {}
    failures += [f"the failing hidden test for {', '.join(sorted(ids))} checks: {checks[name]}"
                 for name, ids in sorted(by_file.items()) if name in checks]
    if "failing_tests" in hidden:
        hidden["failing_acceptance"] = aids
    for slot in acc.values():
        slot["hidden"] = len(slot.get("hidden", []))
        failed = slot.get("failed", [])
        slot["failed"] = [t for t in failed if not _hidden(t, hidden_paths)]
        slot["hidden_failed"] = len(failed) - len(slot["failed"])
