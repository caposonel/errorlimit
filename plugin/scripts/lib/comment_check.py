from __future__ import annotations

import io
import json
import re
import tempfile
import textwrap
import time
import tokenize
from collections import Counter
from pathlib import Path

from lib.core import git

HASH = frozenset({".py", ".pyw", ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".rb", ".pl", ".r"})
SLASH = frozenset({".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".go", ".rs", ".java", ".kt", ".kts", ".cs",
                   ".c", ".h", ".cc", ".cpp", ".hpp", ".swift", ".php", ".scala", ".dart", ".css", ".scss", ".less"})
DASH = frozenset({".lua", ".luau", ".sql"})
MARKUP = frozenset({".html", ".htm", ".vue", ".svelte"})
BATCH = frozenset({".bat", ".cmd"})
CODE = HASH | SLASH | DASH | MARKUP | BATCH | {".ipynb"}
DIRECTIVE = re.compile(r"(noqa|type:\s*ignore|pragma|pylint:|mypy:|pyright:|fmt:|isort:|ruff:|shellcheck|"
                       r"requires\s+-|eslint|@ts-|prettier-ignore|nolint|istanbul|#region|#endregion|"
                       r"acceptance:|spdx-license-identifier|copyright|-\*-)", re.I)
SLASH_COMMENT = re.compile(r"^[ \t]*(//[^\n]*|/\*.*?\*/)", re.M | re.S)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)
PS_BLOCK = re.compile(r"<#.*?#>", re.S)
BATCH_COMMENT = re.compile(r"^[ \t]*(@?rem\b[^\n]*|::[^\n]*)", re.M | re.I)
HASH_AFTER = re.compile(r"\s(#)(?=\s|$)")
SLASH_AFTER = re.compile(r"\s(//|/\*)(?=\s|$)")
DASH_AFTER = re.compile(r"\s(--)(?=\s|\[|$)")
MARKS = Path(tempfile.gettempdir()) / "errorlimit-shell-marks"
GENERATED = re.compile(r"generated|decompiled.*", re.I)
MOST_FROM_ONE_COMMAND = 100


def _norm(text: str) -> str:
    return " ".join(text.split())


def _allowed(comment: str) -> bool:
    if comment.startswith(("#!", "//go:", "--!")):
        return True
    body = comment.lstrip("#/*!<-: \t")
    if comment[:3].lower() in ("rem", "@re"):
        body = comment.lstrip("@")[3:].lstrip()
    return bool(DIRECTIVE.match(body))


def _python(text: str) -> list[str]:
    found: list[str] = []
    start, pending = True, None
    try:
        for tok in tokenize.generate_tokens(io.StringIO(textwrap.dedent(text)).readline):
            if tok.type == tokenize.COMMENT:
                found.append(tok.string)
            elif tok.type in (tokenize.NEWLINE, tokenize.ENDMARKER):
                found += [pending] if pending else []
                start, pending = True, None
            elif tok.type not in (tokenize.NL, tokenize.INDENT, tokenize.DEDENT):
                pending = tok.string if tok.type == tokenize.STRING and start else None
                start = False
    except tokenize.TokenError:
        pass
    except (IndentationError, SyntaxError):
        return [line.strip() for line in text.splitlines() if line.strip().startswith("#")]
    return found


def _after_code(text: str, marker: re.Pattern) -> list[str]:
    found: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith(("#", "/", "*", "--", "<!--")):
            continue
        for m in marker.finditer(line):
            before = line[:m.start(1)]
            if all(len(re.findall(rf"(?<!\\){q}", before)) % 2 == 0 for q in "'\"`"):
                found.append(line[m.start(1):].strip())
                break
    return found


def comments(text: str, suffix: str) -> Counter:
    text = text.removeprefix("\ufeff")
    if suffix in (".py", ".pyw", ".ipynb"):
        found = _python(text)
    elif suffix in HASH:
        found = [line.strip() for line in text.splitlines() if line.strip().startswith("#")]
        found += _after_code(text, HASH_AFTER)
        found += PS_BLOCK.findall(text) if suffix in (".ps1", ".psm1") else []
    elif suffix in DASH:
        found = [line.strip() for line in text.splitlines() if line.strip().startswith("--")]
        found += _after_code(text, DASH_AFTER)
        found += [m.group(1) for m in SLASH_COMMENT.finditer(text)] if suffix == ".sql" else []
    elif suffix in BATCH:
        found = [m.group(1) for m in BATCH_COMMENT.finditer(text)]
    else:
        found = [m.group(1) for m in SLASH_COMMENT.finditer(text)] + _after_code(text, SLASH_AFTER)
        found += HTML_COMMENT.findall(text) if suffix in MARKUP else []
    return Counter(_norm(c) for c in found if not _allowed(c.strip()))


def _notebook_code(text: str) -> str:
    try:
        cells = json.loads(text).get("cells") or [] if text.strip() else []
    except (json.JSONDecodeError, AttributeError):
        return ""
    sources = [c.get("source") or "" for c in cells if isinstance(c, dict) and c.get("cell_type") == "code"]
    return "\n".join(s if isinstance(s, str) else "".join(s) for s in sources)


def _pairs(tool_name: str, tool_input: dict, path: Path) -> list[tuple[str, str]]:
    before = path.read_text(encoding="utf-8", errors="replace") if path.is_file() else ""
    if tool_name == "NotebookEdit":
        if tool_input.get("cell_type") == "markdown" or tool_input.get("edit_mode") == "delete":
            return []
        return [(_notebook_code(before), str(tool_input.get("new_source") or ""))]
    if tool_name == "Write":
        return [(before, str(tool_input.get("content") or ""))]
    raw = tool_input.get("edits") or [] if tool_name == "MultiEdit" else [tool_input] if tool_name == "Edit" else []
    edits = [(str(e.get("old_string") or ""), str(e.get("new_string") or ""), bool(e.get("replace_all")))
             for e in raw if isinstance(e, dict)]
    after = before
    for old, new, every in edits:
        if not old or old not in after:
            return [(old, new) for old, new, _ in edits]
        after = after.replace(old, new) if every else after.replace(old, new, 1)
    return [(before, after)] if edits else []


def scratch(path: Path, root: Path) -> bool:
    path = path.resolve()
    return path.is_relative_to(Path(tempfile.gettempdir()).resolve()) and not path.is_relative_to(root.resolve())


def added_comments(tool_name: str, tool_input: dict, path: Path, root: Path) -> list[str]:
    suffix = path.suffix.lower()
    if suffix not in CODE or scratch(path, root):
        return []
    pairs = _pairs(tool_name, tool_input, path)
    if suffix == ".ipynb" and tool_name != "NotebookEdit":
        pairs = [(_notebook_code(old), _notebook_code(new)) for old, new in pairs]
    out: Counter = Counter()
    for old, new in pairs:
        out += comments(new, suffix) - comments(old, suffix)
    if out:
        out -= comments(_committed(path), suffix)
    return list(out.elements())


def _committed(path: Path) -> str:
    proc = git(path.parent, "show", f"HEAD:./{path.name}") if path.parent.is_dir() else None
    if proc is None or proc.returncode != 0:
        return ""
    return _notebook_code(proc.stdout) if path.suffix.lower() == ".ipynb" else proc.stdout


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
        return float(mark.read_text(encoding="utf-8") or 0) - 1 if mark and mark.is_file() else None
    except (OSError, ValueError):
        return None


def shell_added(payload: dict, root: Path) -> dict[str, list[str]]:
    mark = _mark(payload)
    if not mark or not mark.is_file():
        return {}
    started = float(mark.read_text(encoding="utf-8") or 0) - 1
    mark.unlink()
    found: dict[str, list[str]] = {}
    for top in _checkouts(payload, root):
        status = git(top, "status", "--porcelain", "-z", "-uall")
        for entry in status.stdout.split("\0") if status.returncode == 0 else []:
            path = top / entry[3:]
            if len(entry) < 4 or path.suffix.lower() not in CODE or not path.is_file():
                continue
            if path.stat().st_mtime < started or scratch(path, root):
                continue
            if any(GENERATED.fullmatch(part) for part in Path(entry[3:]).parts[:-1]):
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            if path.suffix.lower() == ".ipynb":
                text = _notebook_code(text)
            new = comments(text, path.suffix.lower()) - comments(_committed(path), path.suffix.lower())
            if new:
                found[path.as_posix()] = list(new.elements())
    return {} if sum(len(v) for v in found.values()) > MOST_FROM_ONE_COMMAND else found


def _checkouts(payload: dict, root: Path, most: int = 8) -> list[Path]:
    command = str((payload.get("tool_input") or {}).get("command") or "")
    cwd = Path(payload.get("cwd") or root)
    words = [a or b or c for a, b, c in re.findall(r'"([^"]+)"|\'([^\']+)\'|([^\s;&|<>()]+)', command)]
    places = [root] + [Path(re.sub(r"^/([a-zA-Z])/", r"\1:/", w)) for w in words if "/" in w or "\\" in w]
    tops: list[Path] = []
    for place in places[:40]:
        place = place if place.is_absolute() else cwd / place
        try:
            folder = (place if place.is_dir() else place.parent).resolve()
            if not folder.is_dir() or any(folder == t or t in folder.parents for t in tops):
                continue
        except OSError:
            continue
        top = git(folder, "rev-parse", "--show-toplevel")
        if top.returncode == 0 and Path(top.stdout.strip()).resolve() not in tops:
            tops.append(Path(top.stdout.strip()).resolve())
        if len(tops) >= most:
            break
    return tops


def shell_reason(found: dict[str, list[str]]) -> str:
    total = sum(len(v) for v in found.values())
    files = ", ".join(list(found)[:5])
    shown = "; ".join(f"`{c[:80]}`" for v in found.values() for c in v[:2])[:400]
    shown = shown.encode("ascii", "backslashreplace").decode("ascii")
    return (f"this command wrote {total} new comment line(s) into {files}: {shown}. Rule: no new "
            "code comments, docstrings included, through any tool. Remove them now with the Edit tool; put the "
            "meaning in a name, a type or a test.")


def deny_reason(rel: str, found: list[str]) -> str:
    shown = "; ".join(f"`{c[:80]}`" for c in found[:3]).encode("ascii", "backslashreplace").decode("ascii")
    return (f"this edit adds {len(found)} comment line(s) to {rel}: {shown}. Rule: no new code "
            "comments, docstrings included; they go stale and excuse workarounds. Fix the root cause instead of "
            "explaining a workaround, and put the meaning in a name, a type or a test. Allowed: tool directives "
            "with the reason on the same line (noqa, type: ignore[...], eslint-disable, @ts-expect-error), shebangs, "
            "licence lines, `acceptance:` tags. Redo the edit without the comment.")
