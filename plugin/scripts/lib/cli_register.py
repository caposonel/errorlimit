from __future__ import annotations

import importlib
from typing import Any, Callable

from lib.core import cmd_hook


def _lazy(module: str, func: str) -> Callable[[Any], int]:
    def run(args: Any) -> int:
        return getattr(importlib.import_module(f"lib.{module}"), func)(args)
    return run


def register(subparsers: Any, common: Callable[[Any], Any]) -> None:

    def add(name: str, help_text: str, func: Callable[[Any], int],
            configure: Callable[[Any], None] | None = None) -> Any:
        parser = subparsers.add_parser(name, help=help_text, description=help_text)
        common(parser)
        if configure is not None:
            configure(parser)
        parser.set_defaults(func=func)
        return parser

    def unused_args(p: Any) -> None:
        p.add_argument("paths", nargs="+", help="code files or folders (.py, .js, .ts and the like) to scan")

    def promote_args(p: Any) -> None:
        p.add_argument("--from", dest="from_dir", help="staging directory")
        p.add_argument("--undo", metavar="TIME",
                       help="take one promotion back out: its time in .errorlimit/promotions.jsonl, or `last`")
        p.add_argument("--reason", help="with --undo: why, logged")

    add("hook", "run a hook handler (reads the event JSON from stdin)", cmd_hook,
        lambda p: p.add_argument("event"))
    add("promote-tests", "move staged tests into tests/ or tests/hidden/", _lazy("promote", "cmd_promote"), promote_args)
    add("unused", "list top-level code nothing uses, unused imports and copied 8-line blocks",
        _lazy("deslop", "cmd_unused"), unused_args)
