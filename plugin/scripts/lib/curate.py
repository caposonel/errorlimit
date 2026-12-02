from __future__ import annotations

import csv
import hashlib
import os
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from lib import emails
from lib.bash_self import SCRIPT
from lib.core import CliError, git, output, read_text, resolve_root

GROUPS = ("dead path", "duplicate copy", "copy-like name", "credential-like file", "installer", "tool folder")
IF_Y = {"dead path": "fix or remove the line", "duplicate copy": "Recycle Bin", "copy-like name": "Recycle Bin",
        "credential-like file": "move out of the folder", "installer": "Recycle Bin", "tool folder": "add to .gitignore"}
TICK = re.compile(r"`([^`\n]{3,300})`")
ABSOLUTE = re.compile(r"^(?:[A-Za-z]:[\\/]|~[\\/]|/[a-z]/)")
RELATIVE = re.compile(r"^(?!\.\.)[\w.@()+-][\w .@()+-]*(/[\w.@()+-][\w .@()+-]*)+/?$")
NOT_A_PATH = re.compile(r"[<>*?{}$|]|\.\.\.|://")
COPY = re.compile(r"(?i)( \(\d+\)\.[^.]+$| - copy(\.[^.]+)?$|^copy of |\.(bak|old|orig)$|^~\$)")
CREDENTIAL = re.compile(r"(?i)(recovery[-_ ]?codes|^pw\.txt$|^passwords?\.(txt|csv|xlsx|docx)$|\.pem$|^id_rsa|"
                        r"^credentials?\.(txt|json)$)")
INSTALLER = re.compile(r"(?i)\.(exe|msi|dmg|pkg)$")
TOOL_DIRS = {"node_modules", ".venv", "venv", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
SKIP_DIRS = TOOL_DIRS | {".git", ".errorlimit", ".claude"}
SHEET_COLUMNS = ["#", "Group", "Item", "Size (MB)", "If y", "Suggest", "y/n"]
KEEP_FILE = "curation-keep.txt"
MIN_DUPLICATE = 1024
START_SECONDS = 2.0


def claude_home() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def loaded_files(home: Path, root: Path) -> list[Path]:
    from lib.rule_files import sources
    files = [Path(s["path"]) for s in sources(home, root) if s.get("path")]
    memory = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(root)) / "memory"
    return files + sorted(memory.glob("*.md")) + sorted(home.glob("skills/*/SKILL.md"))


def _as_path(token: str) -> Path | None:
    token = token.strip().strip("\"'")
    if not ABSOLUTE.match(token) or NOT_A_PATH.search(token):
        return None
    token = re.sub(r"^/([a-z])/", lambda m: m.group(1).upper() + ":/", token)
    return Path(os.path.expanduser(token))


def _relative(token: str, root: Path, where: Path) -> Path | None:
    token = token.strip().strip("\"'").replace("\\", "/")
    if not RELATIVE.match(token) or NOT_A_PATH.search(token) or not (root / token.split("/", 1)[0]).is_dir():
        return None
    return None if (where.parent / token).exists() else root / token


def dead_paths(files: list[Path], root: Path) -> list[dict]:
    out = []
    for f in files:
        for m in TICK.finditer(read_text(f)):
            p = _as_path(m.group(1)) or _relative(m.group(1), root, f)
            if p is not None and not p.exists():
                out.append({"group": "dead path", "item": m.group(1).strip(), "path": m.group(1).strip(),
                            "where": str(f), "size_mb": ""})
    return out


def folder_files(root: Path, deadline: float) -> tuple[list[str], bool]:
    if (root / ".git").exists():
        proc = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        if proc.returncode == 0:
            return [p for p in proc.stdout.split("\0") if p and (root / p).is_file()], False
    found = []
    for d, dirs, files in os.walk(root):
        rel = Path(d).relative_to(root)
        if rel.parts and (Path(d) / ".git").exists():
            found += [(rel / p).as_posix() for p in folder_files(Path(d), deadline)[0]]
            dirs[:] = []
            continue
        found += [(rel / x).as_posix() + "/" for x in dirs if x in TOOL_DIRS]
        dirs[:] = [x for x in dirs if x not in SKIP_DIRS]
        found += [(rel / f).as_posix() for f in files]
        if time.monotonic() > deadline:
            return found, True
    return found, False


def clutter(root: Path, files: list[str], deadline: float) -> tuple[list[dict], bool]:
    out, tools, sizes = [], set(), defaultdict(list)
    for rel in files:
        parts = rel.rstrip("/").split("/")
        hit = next((i for i, part in enumerate(parts) if part in TOOL_DIRS), None)
        if hit is not None:
            tools.add("/".join(parts[:hit + 1]))
            continue
        if rel.endswith("/") or parts[0] in (".errorlimit", ".claude"):
            continue
        name = parts[-1]
        for group, pattern in (("copy-like name", COPY), ("credential-like file", CREDENTIAL), ("installer", INSTALLER)):
            if pattern.search(name):
                out.append({"group": group, "item": rel, "path": str(root / rel), "size_mb": _mb(root / rel)})
        size = (root / rel).stat().st_size
        if size >= MIN_DUPLICATE and name not in ("PLAN.md", "PLAN.approved.md"):
            sizes[size].append(rel)
    out += [{"group": "tool folder", "item": t, "path": str(root / t), "size_mb": ""} for t in sorted(tools)]
    for size, rels in sorted(sizes.items()):
        if len(rels) < 2:
            continue
        if time.monotonic() > deadline:
            return out, True
        by_hash = defaultdict(list)
        for rel in sorted(rels):
            by_hash[hashlib.sha256((root / rel).read_bytes()).hexdigest()].append(rel)
        for same in by_hash.values():
            out += [{"group": "duplicate copy", "item": rel, "path": str(root / rel), "same_as": same[0],
                     "size_mb": _mb(root / rel)} for rel in same[1:]]
    return out, False


def _mb(path: Path) -> str:
    return f"{path.stat().st_size / 1_000_000:.2f}"


def _key(r: dict) -> str:
    return f"{r['group']}\t{r['path']}"


def kept(home: Path) -> set[str]:
    return set(read_text(home / KEEP_FILE).splitlines()) - {""}


def scan(home: Path, root: Path, seconds: float = 60) -> dict:
    deadline = time.monotonic() + seconds
    root = Path(root).resolve()
    keep = kept(home)
    dead = [r for r in dead_paths(loaded_files(home, root), root) if _key(r) not in keep]
    if root in (Path.home().resolve(), Path(root.anchor)):
        return {"root": str(root), "dead": dead, "clutter": [], "emails": {}, "email_readers": [], "partial": True,
                "skipped": "home folder or drive root"}
    files, partial = folder_files(root, deadline)
    found, late = clutter(root, files, deadline)
    found = [r for r in found if _key(r) not in keep]
    mail, readers, cut = emails.folders(root, deadline, SKIP_DIRS)
    return {"root": str(root), "dead": dead, "clutter": found, "emails": mail, "email_readers": readers,
            "partial": partial or late or cut or time.monotonic() > deadline}


def _plural(label: str, n: int) -> str:
    return label if n == 1 else (label[:-1] + "ies" if label.endswith("y") else label + "s")


def counts(res: dict) -> list[str]:
    rows = res["dead"] + res["clutter"]
    return [f"{n} {_plural(g, n)}" for g in GROUPS if (n := sum(r["group"] == g for r in rows))]


def start_line(home: Path, root: Path) -> str | None:
    try:
        res = scan(home, root, START_SECONDS)
    except Exception as exc:
        return f"curation: the scan failed ({type(exc).__name__}: {exc})"[:300]
    parts, mail = counts(res), res.get("emails") or {}
    cut = " (scan cut short)" if res["partial"] else ""
    lines = [f"curation: {', '.join(parts)}{cut}; /errorlimit:curate lists them for the owner's y/n"] if parts else []
    if mail:
        shown = ", ".join(f"{f} ({n})" for f, n in sorted(mail.items(), key=lambda x: -x[1])[:3])
        readers, run = res.get("email_readers") or [], f"python3 \"{SCRIPT.as_posix()}\" curate emails"
        lines.append(f"emails: {sum(mail.values())} saved {_plural('email', sum(mail.values()))} in {len(mail)} "
                     f"{_plural('folder', len(mail))}{cut} ({shown}{', ...' if len(mail) > 3 else ''}). " + (
                         f"This project's code reads saved emails ({', '.join(readers[:3])}"
                         f"{', ...' if len(readers) > 3 else ''}), so they stay: convert a folder only when the owner "
                         f"says so (`{run} --folder F`)." if readers else
                         f"Any agent runs `{run}` (all) or with `--folder F`: each folder gets emails.txt and "
                         "attachments/, checked, and the originals go to the Recycle Bin; read emails.txt."))
    return "\n".join(lines) or None


def rows(res: dict) -> list[dict]:
    order = {g: i for i, g in enumerate(GROUPS)}
    items = sorted(res["dead"] + res["clutter"], key=lambda r: (order[r["group"]], r["item"]))
    return [{"#": i, **r} for i, r in enumerate(items, 1)]


def _item_text(r: dict) -> str:
    return r["item"] + (f" (in {r['where']})" if r.get("where") else f" (same as {r['same_as']})"
                        if r.get("same_as") else "")


def render(res: dict) -> str:
    lines = [f"curation scan of {res['root']}" + (" (cut short)" if res["partial"] else "")]
    lines += [f"{r['#']}. {r['group']}: {_item_text(r)}; if y: {IF_Y[r['group']]}" for r in rows(res)]
    lines += [f"saved emails: {f} ({n}); `curate emails --folder \"{f}\"` turns them into emails.txt"
              for f, n in sorted((res.get("emails") or {}).items())]
    return "\n".join(lines) if len(lines) > 1 else lines[0] + ": nothing found"


def write_sheet(res: dict, path: Path) -> None:
    with Path(path).open("w", encoding="utf-8-sig", newline="") as f:
        out = csv.writer(f)
        out.writerow(SHEET_COLUMNS)
        for r in rows(res):
            out.writerow([r["#"], r["group"], _item_text(r), r["size_mb"], IF_Y[r["group"]],
                          "n" if r["group"] == "tool folder" else "y", ""])


def keep_answers(home: Path, root: Path, sheet: Path, seconds: float) -> tuple[int, int]:
    if not Path(sheet).is_file():
        raise CliError(f"{sheet}: not found")
    table = list(csv.reader(read_text(sheet).splitlines()))
    head = table[0] if table else []
    if not {"Group", "Item", "y/n"} <= set(head):
        raise CliError(f"{sheet}: no Group, Item and y/n columns; save it as CSV with commas")
    g, i, a = (head.index(c) for c in ("Group", "Item", "y/n"))
    noes = {(row[g], row[i]) for row in table[1:] if len(row) > a and row[a].strip().lower() in ("n", "no")}
    res = scan(home, root, seconds)
    found = {(r["group"], _item_text(r)): _key(r) for r in res["dead"] + res["clutter"]}
    new = sorted({found[n] for n in noes if n in found})
    if new:
        with (home / KEEP_FILE).open("a", encoding="utf-8") as f:
            f.writelines(k + "\n" for k in new)
    return len(new), len(noes) - len(new)


def cmd_curate(args: Any) -> int:
    action, sheet = getattr(args, "action", None), getattr(args, "sheet", None)
    if action not in ("scan", "keep", "emails") or (action == "keep" and not sheet):
        raise CliError("usage: errorlimit curate scan [--sheet FILE] [--seconds N] | errorlimit curate keep --sheet FILE")
    if action == "emails":
        root, folder = resolve_root(args), getattr(args, "folder", None)
        found, readers, _ = emails.folders(root, float("inf"), SKIP_DIRS) if not folder else ({}, [], False)
        if readers:
            raise CliError(f"this project's code reads saved emails ({', '.join(readers[:5])}); converting every "
                           "folder would remove its input. Convert one folder with --folder F once the owner agrees.")
        named = [Path(folder).expanduser()] if folder else [Path(f) for f in found]
        done = [emails.to_text(f if f.is_absolute() else root / f) for f in named]
        output(args, {"folders": done}, "\n".join(
            f"{r['folder']}: {r['written']} email(s) written to {emails.TEXT_FILE}, {r['already']} already there, "
            f"{r['attachments']} attachment file(s), {r['recycled']} original(s) sent to the Recycle Bin"
            + "".join(f"\nkept: {n} ({why})" for n, why in r["left"]) for r in done) or "no saved emails found")
        return 0
    home = Path(getattr(args, "claude_home", None) or claude_home()).expanduser()
    seconds = float(getattr(args, "seconds", None) or 60)
    if action == "keep":
        added, missing = keep_answers(home, resolve_root(args), Path(sheet), seconds)
        output(args, {"kept": added, "not_found": missing, "keep_file": str(home / KEEP_FILE)},
               f"kept {added} item(s) in {home / KEEP_FILE}"
               + (f"; {missing} \"n\" row(s) not in a fresh scan (already kept or gone)" if missing else ""))
        return 0
    res = scan(home, resolve_root(args), seconds)
    if getattr(args, "sheet", None):
        write_sheet(res, Path(args.sheet))
    output(args, res, render(res) + (f"\nsheet: {args.sheet}" if getattr(args, "sheet", None) else ""))
    return 0
