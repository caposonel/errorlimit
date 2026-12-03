from __future__ import annotations

import os
import re
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "errorlimit.py"


GEN_TESTS_RE = re.compile(r"\.errorlimit/review/gen-tests-")


def names_only(segment: str) -> bool:
    from lib.bash_rules import tokens
    toks = tokens(segment) or [""]
    head, rest = os.path.basename(toks[0]), toks[1:]
    while head == "git" and rest and rest[0].startswith("-"):
        rest = rest[2:] if rest[0] in ("-C", "-c") else rest[1:]
    opts = [t for t in rest if t.startswith("-")]
    short = "".join(t[1:] for t in opts if not t.startswith("--"))
    if head == "git" and rest and rest[0] in ("add", "commit", "status"):
        return not (set(short) & set("piev") or {"--patch", "--interactive", "--edit", "--verbose"} & set(opts))
    if head == "git":
        return bool(rest) and rest[0] in ("check-ignore", "ls-files")
    if head in ("grep", "egrep", "fgrep"):
        return len(rest) - len(opts) == 1 and "f" not in short and not any(t.startswith("--file") for t in opts)
    return head == "ls"


def reads_writer_folder(segment: str) -> str | None:
    if names_only(segment):
        return None
    if GEN_TESTS_RE.search(segment):
        return "touches hidden tests kept in .errorlimit/review/gen-tests-*"
    return None
