from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

SEEN = Path(tempfile.gettempdir()) / "errorlimit-design-seen"


def guarded(root: Path, where: str, fn: Any, *args: Any) -> tuple[None, None]:
    return None, None


def after_write(root: Path, paths: list[Path]) -> tuple[None, None]:
    return None, None


def after_shell(root: Path, started: float) -> tuple[None, None]:
    return None, None
