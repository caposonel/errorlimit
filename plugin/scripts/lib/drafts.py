from __future__ import annotations

from pathlib import Path
from typing import Any

from lib import facts, sources
from lib.core import load_rules_file, log_event

RULES_FILE = Path(".claude") / "draft_rules.json"


def load_rules(root: Path) -> dict | None:
    return load_rules_file(root, RULES_FILE)[0]


def at_stop(root: Path, payload: dict, last_text: str) -> str | None:
    rules = load_rules(root) or {}
    gate = guarded(root, "stop source check", sources.at_stop, root, payload, last_text)
    return gate or facts.at_stop(root, payload, last_text, rules)


def guarded(root: Path, where: str, fn: Any, *args: Any) -> str | None:
    try:
        return fn(*args)
    except Exception as exc:
        log_event(root, "hook_error", event=where, error=f"draft check: {type(exc).__name__}: {exc}"[:300])
        return None


def after_shell(root: Path, started: float) -> None:
    return None


def after_write(root: Path, paths: list[Path]) -> None:
    return None
