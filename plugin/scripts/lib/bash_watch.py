from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from lib import integrity
from lib.bash_rules import is_artifact
from lib.core import STATE_DIR, _append_jsonl, append_metric, git, log_event, now_iso, save_state, sha256_file

KEEP = 20
PIPELINE_PATHSPEC = (".", ":(exclude).errorlimit/state.json")
CONFIG = ".errorlimit/config.json"
KEPT_SECONDS = 86400
STAGING = f"{STATE_DIR}/tests_staging"
OUTSIDE = "changed outside the session's commands"
MARKS = Path(tempfile.gettempdir()) / "errorlimit-shell-marks"


def _mark(payload: dict) -> Path | None:
    key = re.sub(r"[^\w-]", "", str(payload.get("tool_use_id") or ""))
    return MARKS / key if key else None


def before_shell(payload: dict) -> None:
    mark = _mark(payload)
    if mark:
        MARKS.mkdir(exist_ok=True)
        mark.write_text(str(time.time()), encoding="utf-8")


def shell_started(payload: dict) -> float | None:
    mark = _mark(payload)
    try:
        started = float(mark.read_text(encoding="utf-8") or 0) - 1 if mark and mark.is_file() else None
    except (OSError, ValueError):
        return None
    if started is not None:
        mark.unlink()
    return started


def _key(payload: dict, command: str) -> str:
    from lib.hooks_guard import command_hash
    return str(payload.get("tool_use_id") or command_hash(command))


def work_tree(root: Path) -> str | None:
    own = [p.split(")", 1)[1] for p in PIPELINE_PATHSPEC if p.startswith(":(exclude)")]
    with tempfile.TemporaryDirectory() as tmp:
        index, listing = Path(tmp) / "index", Path(tmp) / "untracked"
        real = Path(root) / git(root, "rev-parse", "--git-path", "index").stdout.strip()
        steps = [("rm", "--cached", "-q", "--ignore-unmatch", "--", *own)]
        if real.is_file():
            shutil.copy2(real, index)
            steps.insert(0, ("add", "-u", "--", *PIPELINE_PATHSPEC))
        untracked = git(root, "ls-files", "-z", "--others", "--exclude-standard", "--", *PIPELINE_PATHSPEC).stdout
        listing.write_text("\0".join(p for p in untracked.split("\0") if p and not is_artifact(p)), encoding="utf-8")
        if listing.stat().st_size:
            steps.append(("--literal-pathspecs", "add", "--pathspec-from-file", str(listing), "--pathspec-file-nul"))
        for args in [*steps, ("write-tree",)]:
            proc = git(root, *args, env={"GIT_INDEX_FILE": str(index)})
            if proc.returncode != 0:
                return None
        return proc.stdout.strip() or None


def before(root: Path, payload: dict, state: dict, command: str) -> None:
    tree = work_tree(root)
    if tree:
        trees = state.setdefault("counters", {}).setdefault("bash_before", {})
        trees[_key(payload, command)] = {"tree": tree}
        for stale in list(trees)[:-KEEP]:
            trees.pop(stale)
        save_state(root, state)


def _saved(root: Path, payload: dict) -> tuple[Path | None, dict]:
    mark = _mark(payload)
    path = mark.with_suffix(".protected") if mark else None
    before = json.loads(path.read_text(encoding="utf-8")) if path and path.is_file() else {}
    return path, before if before.get("root") == str(root) else {}


def protected_before(root: Path, payload: dict) -> None:
    mark = _mark(payload)
    if not mark or os.environ.get(integrity.NESTED_ENV):
        return
    MARKS.mkdir(exist_ok=True)
    for old in MARKS.iterdir():
        try:
            if old.stat().st_mtime < time.time() - KEPT_SECONDS:
                old.unlink()
        except FileNotFoundError:
            continue
    mark.with_suffix(".protected").write_text(json.dumps({"root": str(root), **integrity.snapshot(root)}),
                                              encoding="utf-8")


def config_back(root: Path, payload: dict) -> None:
    path, before = _saved(root, payload)
    was = (before.get("files") or {}).get(CONFIG)
    if was is not None:
        (root / CONFIG).parent.mkdir(parents=True, exist_ok=True)
        (root / CONFIG).write_bytes(was.encode("latin-1"))
        path.write_text(json.dumps({**before, "restored": [CONFIG]}), encoding="utf-8")


def protected_taken(root: Path, payload: dict) -> dict | None:
    path, before = _saved(root, payload)
    if path and path.is_file():
        path.unlink()
    return before or None


def _changes(root: Path, old: str, new: str) -> list[tuple[str, str, str]]:
    out = git(root, "diff-tree", "-r", "--no-renames", "-z", old, new).stdout.split("\0")
    return [(out[i + 1], meta.split()[2], meta.split()[3]) for i, meta in enumerate(out[:-1]) if meta.startswith(":")]


def tests_put_back(root: Path, payload: dict, state: dict, command: str) -> str | None:
    from lib.hooks_session import promoted_test_hashes, unexplained_tests
    entry = ((state.get("counters") or {}).get("bash_before") or {}).get(_key(payload, command))
    old = entry if isinstance(entry, str) else (entry or {}).get("tree")
    new = work_tree(root) if old else None
    if not new or new == old:
        return None
    promoted, loose, back, restored, staged = promoted_test_hashes(root), set(unexplained_tests(root)), [], [], []
    for rel, was, _ in _changes(root, old, new):
        want, existed = promoted.get(rel), bool(was.strip("0"))
        committed = git(root, "rev-parse", "-q", "--verify", f"HEAD:{rel}").stdout.strip() == was
        raw = subprocess.run(["git", "cat-file", "blob", was], cwd=str(root), capture_output=True).stdout if existed else b""
        if want and len(want) == 64 and existed and not committed and sha256_file(root / rel) != want:
            for data in (raw, raw.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")):
                if hashlib.sha256(data).hexdigest() == want:
                    (root / rel).parent.mkdir(parents=True, exist_ok=True)
                    (root / rel).write_bytes(data)
                    back.append(rel)
                    break
        elif rel not in loose:
            continue
        elif not existed:
            target = root / STAGING / Path(rel).relative_to("tests")
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(root / rel, target)
            staged.append(rel)
        elif committed and git(root, "checkout", "HEAD", "--", rel).returncode == 0:
            restored.append(rel)
        elif not committed:
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_bytes(raw)
            restored.append(rel)
    if not (back or restored or staged):
        return None

    def some(names: list[str]) -> str:
        return ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")

    append_metric(root, "guard_deny", event="post-bash", rule="tests_put_back")
    said = [f"`{command[:150]}` changed existing tests (rule: an existing test is not edited or deleted)."]
    if back:
        said.append(f"It deleted or changed {some(back)}: tests errorlimit promoted that are not committed yet, so git "
                    "has no copy. errorlimit put them back as promoted. To take a promotion out: `errorlimit "
                    "promote-tests --undo <its time|last> --reason \"...\"`.")
    if restored:
        said.append(f"It deleted or changed {some(restored)}; errorlimit put them back as before the command.")
    if staged:
        said.append(f"It wrote {some(staged)} in the place of a test that was gone; errorlimit moved them to "
                    f"{STAGING}/. A new test is written directly under tests/, under a name no test had.")
    return " ".join(said)


def outside_tests(root: Path, session_id: object) -> tuple[str | None, str | None]:
    from lib.hooks_session import RETIRED, unexplained_tests
    files = unexplained_tests(root)
    if not files:
        return None, None
    named = f"existing tests changed: {', '.join(files[:5])} (rule: an existing test is not edited or deleted)."
    if not integrity.accepts(root, session_id):
        return f"{named} {integrity.NOT_HERE}", None
    failed = [rel for rel in files if not _append_jsonl(root / STATE_DIR / "promotions.jsonl", {
        "path": rel, "sha256": sha256_file(root / rel) or RETIRED, "at": now_iso(), "from": OUTSIDE})]
    log_event(root, "hook", event="outside-tests-accepted", files=[f for f in files if f not in failed], failed=failed)
    if failed:
        return f"{named} errorlimit could not record them in {STATE_DIR}/promotions.jsonl; it tries again now.", None
    return None, (f"errorlimit: {', '.join(files)} changed outside this session's commands and "
                  f"{'is' if len(files) == 1 else 'are'} accepted as changed; a later change is checked again, and one by "
                  "one of this session's commands is put back. Say so in one line in your reply; nothing else is owed.")
