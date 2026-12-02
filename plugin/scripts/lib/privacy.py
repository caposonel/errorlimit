from __future__ import annotations

import fnmatch
import re
from pathlib import Path

DEFAULT_PRIVATE_PATHS = ["*bank*", "*personal*", "*finance*", "*medical*", "*tax*"]


def _pattern_re(pattern: str) -> "re.Pattern[str]":
    flags = 0 if any(ch.isupper() for ch in pattern) else re.I
    return re.compile(fnmatch.translate(pattern), flags)


def private_match(path, patterns=None) -> str | None:
    patterns = DEFAULT_PRIVATE_PATHS if patterns is None else list(patterns or [])
    p = Path(str(path))
    parts = [str(p)] + list(p.parts)
    for pattern in patterns:
        rx = _pattern_re(str(pattern))
        if any(rx.match(part) for part in parts):
            return str(pattern)
    return None
