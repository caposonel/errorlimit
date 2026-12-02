from __future__ import annotations

import importlib
from typing import Any, Callable

from lib.core import SIZES, cmd_hook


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

    def init_args(p: Any) -> None:
        p.add_argument("--test-cmd", dest="test_cmd", help="test command to store in config.json")
        p.add_argument("--force", action="store_true", help="overwrite existing template files")
        p.add_argument("--detect", action="store_true",
                       help="detect the test command from the project (Node rigs, package.json, pytest, unittest) "
                            "and use it unless --test-cmd is given")

    def state_args(p: Any) -> None:
        p.add_argument("action", choices=["get", "set", "repair"])
        p.add_argument("key", nargs="?")
        p.add_argument("value", nargs="?")
        p.add_argument("--reason", default=None)

    def ledger_args(p: Any) -> None:
        p.add_argument("action", choices=["append"])
        p.add_argument("--phase", required=True)
        p.add_argument("--note", required=True)
        p.add_argument("--next", dest="next_step", default=None)

    def brief_args(p: Any) -> None:
        p.add_argument("action", choices=["begin", "draft", "finalize", "check", "retire"])
        p.add_argument("--user-said-file", dest="user_said_file")
        p.add_argument("--user-said", dest="user_said")
        p.add_argument("--size", choices=list(SIZES))
        p.add_argument("--skip-plan", dest="skip_plan", action="store_true")
        p.add_argument("--revise", action="store_true",
                       help="begin: add the owner's new words to the open brief (phase brief or plan) and keep the rest")
        p.add_argument("--reason", default=None, help="retire: the owner's words, logged")
        p.add_argument("--example", action="append", default=None,
                       help="retire the tests of this acceptance example, e.g. F2-A2 (repeatable); the example stays")
        p.add_argument("--feature", action="append", default=None,
                       help="retire this feature and its tests, e.g. F8 (repeatable); only one that never passed "
                            "and is not of the open brief")

    def rules_args(p: Any) -> None:
        p.add_argument("action", choices=["audit", "add"])
        p.add_argument("text", nargs="?", help="for add: the rule, in the fewest words")
        p.add_argument("--everywhere", action="store_true", help="for add: ~/.claude/rules/owner.md, not this project's CLAUDE.md")
        p.add_argument("--claude-home", dest="claude_home", default=None, help="Claude's folder (default: ~/.claude)")

    def curate_args(p: Any) -> None:
        p.add_argument("action", choices=["scan", "keep"])
        p.add_argument("--sheet", default=None, help="scan: also write a y/n sheet (CSV) here; keep: remember its n rows")
        p.add_argument("--seconds", type=float, default=60, help="stop the folder scan after this many seconds")
        p.add_argument("--claude-home", dest="claude_home", default=None, help="Claude's folder (default: ~/.claude)")

    def unused_args(p: Any) -> None:
        p.add_argument("paths", nargs="+", help="code files or folders (.py, .js, .ts and the like) to scan")

    def shots_args(p: Any) -> None:
        p.add_argument("side", choices=["before", "after"])
        p.add_argument("url", nargs="?", help="before: the page address, e.g. http://localhost:5173")
        p.add_argument("--name", default="page", help="before: a plain name for this page, e.g. 'Home page'")
        p.add_argument("--do", action="append", default=None,
                       help="before: a step run in the page before each shot, e.g. \"scrollTo(0, 400)\" (repeatable)")
        p.add_argument("--size", action="append", default=None, help="before: width x height, e.g. 390x844 (repeatable)")

    def config_args(p: Any) -> None:
        p.add_argument("action", choices=["get", "set"])
        p.add_argument("key", nargs="?", help="dotted key, e.g. review.test_adequacy.enabled")
        p.add_argument("value", nargs="?", help="true/false, numbers and JSON lists are parsed; text stays text")
        p.add_argument("--reason", default=None)

    def accept_args(p: Any) -> None:
        p.add_argument("--verdict", required=True, choices=["accept", "reject", "escalate"])
        p.add_argument("--prediction", default=None,
                       help="what the owner expected to see, said before the result was shown; leave out when none was given")
        p.add_argument("--reason", required=True)
        p.add_argument("--observation", default=None,
                       help="what the owner saw in a manual test, in their words; stored in the ledger (R3)")

    add("init", "write the errorlimit templates into the project", _lazy("init_project", "cmd_init"), init_args)
    add("facts", "print the read-only facts /errorlimit:setup-project starts from (no init needed)",
        _lazy("init_project", "cmd_facts"))
    add("hook", "run a hook handler (reads the event JSON from stdin)", cmd_hook,
        lambda p: p.add_argument("event"))
    add("status", "print the five-line status card: changed, verified, unverified, open, next",
        _lazy("commands", "cmd_status"))
    add("state", "read or set state with logging; repair a reset state from the log", _lazy("commands", "cmd_state"), state_args)
    add("ledger", "append to PROGRESS.md and ledger.jsonl", _lazy("commands", "cmd_ledger"), ledger_args)
    add("brief", "translator brief lifecycle: begin, draft, finalize, check, retire", _lazy("brief", "cmd_brief"), brief_args)
    add("plan", "plan critique packet and approval", _lazy("plan", "cmd_plan"),
        lambda p: p.add_argument("action", choices=["critique", "approve"]))
    add("config", "read or set .errorlimit/config.json keys (dotted keys; the only config write path for the agent)",
        _lazy("commands", "cmd_config"), config_args)
    add("accept", "record the owner's verdict; a reject retires the round's features and their tests",
        _lazy("commands", "cmd_accept"), accept_args)
    add("rules", "count the rules a session loads (rules audit); save a rule the owner asked for to a file (rules add)",
        _lazy("rule_files", "cmd_rules"), rules_args)
    add("curate", "list dead paths in loaded files and clutter in the folder for the owner's y/n (curate scan)",
        _lazy("curate", "cmd_curate"), curate_args)
    add("unused", "list top-level code nothing uses, unused imports and copied 8-line blocks (deslop evidence)",
        _lazy("deslop", "cmd_unused"), unused_args)
    add("shots", "screenshots of pages before and after a change, side by side (shots before <address>, then shots after)",
        _lazy("shots", "cmd_shots"), shots_args)
    add("handoffs", "list the sessions cleared in the last 15 minutes whose handoff is unread, each once, and the message "
        "that makes one load it (run by the scheduled task errorlimit-load-handoffs)", _lazy("handoff", "cmd_handoffs"),
        lambda p: p.add_argument("--wait", type=float, default=0,
                                 help="seconds to wait for a session whose clear was allowed and has not ended its turn"))
    add("screen","for tests: start the app, look at a page in the installed Chrome, print the measure (spec on stdin)",
        _lazy("screen_check", "cmd_screen"))
