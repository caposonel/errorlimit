from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import time
from collections import Counter
from pathlib import Path
from typing import Any

from lib.core import STATE_DIR, atomic_write, git, log_event, output, read_text, resolve_root, save_state
from lib.design import SEEN

PY = {".py"}
JS = {".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx"}
JS_DEF = re.compile(r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?"
                    r"(?:function\s*\*?\s*([A-Za-z_$][\w$]*)|(?:const|let|var|class)\s+([A-Za-z_$][\w$]*))", re.M)
WINDOW = 8
MAX_FILE = 512_000
DUE_LINES = 1000


def is_test(path: Path) -> bool:
    name = path.name.lower()
    return (name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py" or ".test." in name
            or ".spec." in name or "tests" in path.parts or "__tests__" in path.parts)


def definitions(text: str, suffix: str) -> dict[str, int]:
    if suffix in JS:
        return {m.group(1) or m.group(2): text.count("\n", 0, m.start()) + 1 for m in JS_DEF.finditer(text)}
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    found: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found[node.name] = node.lineno
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                if isinstance(target, ast.Name):
                    found[target.id] = node.lineno
    return {k: v for k, v in found.items() if not k.startswith("__")}


def imports(text: str) -> dict[str, int]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return {}
    lines = text.splitlines()
    found: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)) and "noqa" not in lines[node.lineno - 1]:
            for alias in node.names:
                name = (alias.asname or alias.name).split(".")[0]
                if name not in ("*", "annotations"):
                    found[name] = node.lineno
    return found


def uses(top: Path, names: list[str]) -> Counter:
    if not names:
        return Counter()
    proc = git(top, "grep", "-I", "-w", "-o", "-h", "--untracked", "-E", "-e", "|".join(map(re.escape, names)))
    return Counter(proc.stdout.split()) if proc.returncode in (0, 1) else Counter()


def py_uses(top: Path, names: list[str], path: Path) -> Counter:
    if not names:
        return Counter()
    proc = git(top, "grep", "-I", "-l", "-w", "--untracked", "-E", "-e", "|".join(map(re.escape, names)), "--", "*.py")
    if proc.returncode not in (0, 1):
        return Counter()
    module = path.stem
    named = re.compile(rf"\b{re.escape(module)}\b")
    texts = [t for rel in proc.stdout.splitlines()
             if (t := read_text(top / rel)) and ((top / rel).resolve() == path.resolve() or named.search(t))]
    alias = re.compile(rf"\b{re.escape(module)}\s+as\s+(\w+)"
                       rf"|(\w+)\s*=\s*(?:importlib\.)?import_module\(\s*[\"'](?:[\w.]*\.)?{re.escape(module)}[\"']")
    owners = {module} | {a or b for t in texts for a, b in alias.findall(t)}
    word = re.compile(rf"(?:(?<![\w.])|\b(?:{'|'.join(map(re.escape, sorted(owners)))})\.)"
                      rf"({'|'.join(map(re.escape, names))})\b")
    return Counter(m.group(1) for t in texts for m in word.finditer(t))


def windows(text: str) -> dict[str, list[tuple[int, int]]]:
    rows = [(i + 1, line.strip()) for i, line in enumerate(text.splitlines()) if line.strip()]
    out: dict[str, list[tuple[int, int]]] = {}
    for k in range(len(rows) - WINDOW + 1):
        chunk = [t for _, t in rows[k:k + WINDOW]]
        if sum(len(t) > 15 for t in chunk) >= WINDOW - 2:
            out.setdefault(hashlib.md5("\n".join(chunk).encode()).hexdigest(), []).append((rows[k][0], rows[k + WINDOW - 1][0]))
    return out


def copies(path: Path, shown: str, text: str, base: str, top: Path, deadline: float) -> list[tuple[str, str]]:
    old = windows(base)
    new = {h: spots for h, spots in windows(text).items() if h not in old}
    hits: dict[str, list[tuple[tuple[int, int], tuple[int, int]]]] = {}
    for spots in new.values():
        if len(spots) > 1:
            hits.setdefault(shown, []).append((spots[1], spots[0]))
    group = PY if path.suffix.lower() in PY else JS
    listed = git(top, "ls-files", "-co", "--exclude-standard").stdout.splitlines() if new else []
    for rel in listed:
        other = top / rel
        if time.monotonic() > deadline:
            break
        if other.suffix.lower() not in group or other.resolve() == path.resolve() or not other.is_file() \
                or other.stat().st_size > MAX_FILE:
            continue
        for h, spots in windows(read_text(other)).items():
            if h in new:
                hits.setdefault(rel, []).append((new[h][0], spots[0]))
    return [(f"{path}|copy|{where}",
             f"{shown} lines {min(a for (a, _), _ in pairs)}-{max(b for (_, b), _ in pairs)} repeat {where} lines "
             f"{min(c for _, (c, _) in pairs)}-{max(d for _, (_, d) in pairs)}")
            for where, pairs in hits.items()]


def check_file(path: Path, base: str, deadline: float) -> list[tuple[str, str]]:
    suffix = path.suffix.lower()
    if suffix not in PY | JS or is_test(path) or not path.is_file() or path.stat().st_size > MAX_FILE:
        return []
    proc = git(path.parent, "rev-parse", "--show-toplevel")
    if proc.returncode != 0:
        return []
    top = Path(proc.stdout.strip())
    shown = Path(os.path.relpath(path, top)).as_posix()
    text = read_text(path)
    old = definitions(base, suffix)
    new = {name: line for name, line in definitions(text, suffix).items() if name not in old}
    counts = py_uses(top, list(new), path) if suffix in PY else uses(top, list(new))
    found = [(f"{path}|{name}", f"`{name}` ({shown}:{line}) is used nowhere")
             for name, line in new.items() if counts[name] == 1]
    if suffix in PY:
        old_imports = imports(base)
        found += [(f"{path}|import|{name}", f"import `{name}` ({shown}:{line}) is never used")
                  for name, line in imports(text).items()
                  if name not in old_imports and len(re.findall(rf"\b{re.escape(name)}\b", text)) == 1]
    return found + copies(path, shown, text, base, top, deadline)


def base_text(path: Path, since: float | None) -> str:
    rev = "HEAD"
    if since is not None:
        rev = git(path.parent, "rev-list", "-1", f"--before=@{int(since)}", "HEAD").stdout.strip()
    proc = git(path.parent, "show", f"{rev}:./{path.name}") if rev else None
    return proc.stdout if proc is not None and proc.returncode == 0 else ""


def session_files(payload: dict) -> tuple[list[Path], float | None]:
    transcript = Path(str(payload.get("transcript_path") or ""))
    if not payload.get("transcript_path") or not transcript.is_file():
        return [], None
    from lib.facts import session_events
    files: list[Path] = []
    for event in session_events(transcript):
        what = str((event.get("input") or {}).get("file_path") or "")
        if event.get("name") in ("Write", "Edit", "MultiEdit") and what and Path(what) not in files:
            files.append(Path(what))
    return files, transcript.stat().st_ctime


def at_stop(root: Path, payload: dict) -> str | None:
    files, since = session_files(payload)
    deadline = time.monotonic() + 2
    found = [f for path in files[:20] for f in check_file(path, base_text(path, since), deadline)]
    if not found:
        return None
    memory = root / STATE_DIR / "unused_seen.json"
    memory = memory if memory.parent.is_dir() else SEEN / (re.sub(r"\W+", "_", str(root.resolve())) + ".unused.json")
    seen = set(json.loads(read_text(memory)) if memory.is_file() else [])
    fresh = [text for key, text in found if key not in seen]
    atomic_write(memory, json.dumps(sorted(seen | {key for key, _ in found}), ensure_ascii=False, indent=1))
    if not fresh:
        return None
    return ("errorlimit unused-code check: code written in this session adds " + "; ".join(fresh[:8])
            + ". Delete what is not needed, or call the existing code instead of the copy. If something is used from "
              "outside this checkout, say so in your reply. Sent once.")


def grown_since_pass(root: Path) -> tuple[int, bool]:
    passes = [p.stat().st_mtime for p in (root / STATE_DIR / "drafts" / "deslop").glob("*/candidates.json")]
    log = git(root, "log", "-i", "-E", "--grep=de-?slop", "-n", "50", "--format=%ct %s").stdout.splitlines()
    passes += [int(t) for t, _, subject in (row.partition(" ") for row in log) if re.match(r"de-?slop\b", subject, re.I)]
    since = [f"--since=@{int(max(passes))}"] if passes else []
    added = 0
    for row in git(root, "log", "--numstat", "--format=", *since).stdout.splitlines():
        count, _, rest = row.partition("\t")
        path = Path(rest.partition("\t")[2])
        if count.isdigit() and path.suffix.lower() in PY | JS and not is_test(path):
            added += int(count)
    return added, bool(passes)


def project_due(root: Path, state: dict) -> str | None:
    today = time.strftime("%Y-%m-%d")
    if state.get("deslop_asked") == today:
        return None
    added, had_pass = grown_since_pass(root)
    if added < DUE_LINES:
        return None
    state["deslop_asked"] = today
    save_state(root, state)
    since = "since its last whole-project deslop pass" if had_pass else "and it has never had a whole-project deslop pass"
    return (f"Verification passed. {added} lines of code were added to this project {since}. Run "
            "/errorlimit:deslop whole project now; its checked items are applied without asking the owner.")


def guarded(root: Path, fn: Any, *args: Any) -> str | None:
    try:
        return fn(root, *args)
    except Exception as exc:
        if (root / STATE_DIR).is_dir():
            log_event(root, "hook_error", event="stop", error=f"deslop check: {type(exc).__name__}: {exc}"[:300])
        return None


def cmd_unused(args: Any) -> int:
    root = resolve_root(args)
    given = [Path(n) if Path(n).is_absolute() else root / n for n in args.paths]
    paths = [p for g in given for p in (sorted(g.rglob("*")) if g.is_dir() else [g])]
    deadline = time.monotonic() + 120
    found = [text for path in paths for _, text in check_file(path, "", deadline)]
    output(args, {"unused": found}, "\n".join(found) or "nothing unused or copied found")
    return 1 if found else 0
