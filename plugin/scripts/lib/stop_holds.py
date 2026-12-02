from __future__ import annotations

from pathlib import Path
from typing import Callable, Iterable

from lib.core import atomic_write, read_text, sha256_text
from lib.hooks_prompt import QUOTED

HOLDS = ("integrity", "verify", "handoff", "draft", "pages")
NAMES = {"deslop": "clean-up", "pages": "web pages", "draft": "draft check", "commit": "uncommitted files",
         "handoff": "hand-off"}
NEXT = ("errorlimit, from the end of your last turn (the stop was not held for these; do them in this turn, after "
        "the owner's request):")


def holds(config: dict | None, rule: str) -> bool:
    listed = (config or {}).get("stop_holds")
    return rule in (listed if isinstance(listed, list) else HOLDS)


def _file(payload: dict) -> Path | None:
    key = str(payload.get("transcript_path") or payload.get("session_id") or "")
    return QUOTED / f"{sha256_text(key)[:16]}.next.txt" if key else None


def sift(config: dict | None, payload: dict,
         gates: Iterable[Callable[[], tuple[str, str | None]]]) -> tuple[str, str | None, list[tuple[str, str]]]:
    reported: list[tuple[str, str]] = []
    carried = _file(payload) is not None
    for gate in gates:
        rule, found = gate()
        if found and (holds(config, rule) or not carried):
            return rule, " ".join([found, *(text for _, text in reported)]), []
        if found:
            reported.append((rule, found))
    return "", None, reported


def keep(payload: dict, reported: list[tuple[str, str]]) -> str:
    path = _file(payload)
    if not reported or path is None:
        return ""
    atomic_write(path, read_text(path) + "".join(f"{text}\n" for _, text in reported))
    return ("errorlimit: noted for the session's next turn, the stop was not held: "
            + ", ".join(NAMES.get(rule, rule) for rule, _ in reported) + ".")


def take(payload: dict) -> list[str]:
    path = _file(payload)
    text = read_text(path).strip() if path else ""
    if not text:
        return []
    path.unlink(missing_ok=True)
    return [NEXT, text]
