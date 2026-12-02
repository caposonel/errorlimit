from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

from lib import bash_rules as rules, folder_sessions
from lib.bash_self import errorlimit_subcommand
from lib.core import append_ledger, append_metric, git, save_state, sha256_file

KEEP = 20


def _key(payload: dict, command: str) -> str:
    from lib.hooks_guard import command_hash
    return str(payload.get("tool_use_id") or command_hash(command))


def before(root: Path, payload: dict, state: dict, command: str) -> None:
    from lib.hooks_guard import project_gate
    from lib.review import work_tree
    counters = state.setdefault("counters", {})
    gate = project_gate(state)
    if not gate:
        counters.pop("bypassed", None)
    subs = [errorlimit_subcommand(seg) for seg in rules.split_segments(command)]
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    if tool_input.get("run_in_background") and {"gen-tests", "promote-tests", "judge"} & set(subs):
        folder_sessions.background(state, payload.get("session_id"))
    tree = work_tree(root)
    if tree:
        trees = counters.setdefault("bash_before", {})
        trees[_key(payload, command)] = {"tree": tree, "watch": bool(gate) and all(s is None for s in subs)}
        for stale in list(trees)[:-KEEP]:
            trees.pop(stale)
    save_state(root, state)


def _changes(root: Path, old: str, new: str) -> list[tuple[str, str, str]]:
    out = git(root, "diff-tree", "-r", "--no-renames", "-z", old, new).stdout.split("\0")
    return [(out[i + 1], meta.split()[2], meta.split()[3]) for i, meta in enumerate(out[:-1]) if meta.startswith(":")]


def _blob(root: Path, rel: str) -> str:
    return git(root, "hash-object", "--", rel).stdout.strip() if (root / rel).is_file() else "0" * 40


def tests_put_back(root: Path, payload: dict, state: dict, command: str) -> str | None:
    from lib.hooks_session import promoted_test_hashes
    from lib.review import work_tree
    entry = ((state.get("counters") or {}).get("bash_before") or {}).get(_key(payload, command))
    old = entry if isinstance(entry, str) else (entry or {}).get("tree")
    new = work_tree(root) if old else None
    if isinstance(entry, dict):
        entry["after"] = new
    if not new or new == old:
        return None
    promoted, back = promoted_test_hashes(root), []
    for rel, was, _ in _changes(root, old, new):
        want = promoted.get(rel)
        if (not want or len(want) != 64 or not was.strip("0") or sha256_file(root / rel) == want
                or git(root, "rev-parse", "-q", "--verify", f"HEAD:{rel}").stdout.strip() == was):
            continue
        raw = subprocess.run(["git", "cat-file", "blob", was], cwd=str(root), capture_output=True).stdout
        for data in (raw, raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")):
            if hashlib.sha256(data).hexdigest() == want:
                (root / rel).parent.mkdir(parents=True, exist_ok=True)
                (root / rel).write_bytes(data)
                back.append(rel)
                break
    if not back:
        return None
    files = ", ".join(back[:8]) + (f" and {len(back) - 8} more" if len(back) > 8 else "")
    append_ledger(root, state.get("phase"), f"a shell command deleted or changed {files}; errorlimit put them back")
    append_metric(root, "guard_deny", event="post-bash", rule="tests_put_back")
    return (f"`{command[:150]}` deleted or changed {files}: tests errorlimit promoted that are not committed yet, so git "
            "has no copy. errorlimit put them back as promoted (rule: the builder never edits tests). To take a "
            "promotion out: `errorlimit promote-tests --undo <its time|last> --reason \"...\"`.")


def unresolved(root: Path, state: dict) -> str | None:
    from lib.hooks_guard import project_gate
    held = (state.get("counters") or {}).get("bypassed") or {}
    left = [rel for rel, blob in held.items() if _blob(root, rel) != blob]
    if not left or not project_gate(state):
        return None
    one = len(left) == 1
    return (f"{', '.join(left[:8])} {'was' if one else 'were'} changed by a shell command while a stop held and "
            f"{'is' if one else 'are'} not back as before. Put {'it' if one else 'them'} "
            "back, then stop.")


def after(root: Path, payload: dict, state: dict, command: str) -> str | None:
    from lib.hooks_guard import edit_decision
    from lib.review import work_tree
    counters = state.setdefault("counters", {})
    entry = (counters.get("bash_before") or {}).pop(_key(payload, command), None)
    old, watch = (entry, True) if isinstance(entry, str) else ((entry or {}).get("tree"), (entry or {}).get("watch"))
    if not old:
        return None
    new = (entry.get("after") if isinstance(entry, dict) else None) or work_tree(root)
    changes = _changes(root, old, new) if new and new != old else []
    folder_sessions.shell_changed(state, payload.get("session_id"), changes)
    if not watch:
        save_state(root, state)
        return None
    held = counters.setdefault("bypassed", {})
    flagged, why = [], ""
    for rel, was, now in changes:
        verdict, reason = edit_decision(root, state, rel)
        if verdict != "deny" or rules.protected_reason(rel):
            continue
        if held.get(rel) == now:
            held.pop(rel)
            continue
        held.setdefault(rel, was)
        flagged.append(rel)
        why = reason
    save_state(root, state)
    if not flagged:
        return None
    files = ", ".join(flagged[:8]) + (f" and {len(flagged) - 8} more" if len(flagged) > 8 else "")
    append_ledger(root, state.get("phase"), f"a shell command changed {files} while the stop held: {why}")
    append_metric(root, "guard_deny", event="post-bash", rule="gate_bypass")
    return (f"`{command[:150]}` changed {files}, which the Edit tool may not change now: {why} errorlimit's stops "
            f"hold for every tool. Put {'it' if len(flagged) == 1 else 'them'} back as before "
            "this command, then follow the stop.")
