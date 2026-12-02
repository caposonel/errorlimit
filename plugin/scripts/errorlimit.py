#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

MODULES = ("lib.core", "lib.verify", "lib.review")
GUARD_EVENTS = {"pre-bash", "pre-edit", "pre-clear"}

try:
    from lib.core import CliError
except Exception:
    class CliError(Exception):  # type: ignore[no-redef]
        pass


def common(parser: argparse.ArgumentParser, top: bool = False) -> None:
    kw = {} if top else {"default": argparse.SUPPRESS}
    parser.add_argument("--project", default=None if top else argparse.SUPPRESS,
                        help="project directory (default: nearest initialized project, else the git root)")
    parser.add_argument("--json", action="store_true", help="machine-readable output on stdout", **kw)


def command_token(argv: list[str]) -> str | None:
    skip = False
    for tok in argv:
        if skip:
            skip = False
            continue
        if tok == "--project":
            skip = True
            continue
        if tok.startswith("-"):
            continue
        return tok
    return None


def build_parser() -> tuple[argparse.ArgumentParser, argparse._SubParsersAction, list[tuple[str, str]]]:
    parser = argparse.ArgumentParser(prog="errorlimit",
                                     description="errorlimit: deterministic gates for an agent working for a "
                                                 "non-coding owner (hooks, brief, verify, review).")
    parser.add_argument("--list-commands", action="store_true", help="print every registered subcommand")
    common(parser, top=True)
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")
    missing: list[tuple[str, str]] = []
    for name in MODULES:
        try:
            module = importlib.import_module(name)
        except ImportError as exc:
            missing.append((name, str(exc)))
            continue
        except Exception as exc:
            missing.append((name, f"{type(exc).__name__}: {exc}"))
            continue
        register = getattr(module, "register", None)
        if callable(register):
            try:
                register(subparsers, common)
            except Exception as exc:
                missing.append((name, f"register failed: {type(exc).__name__}: {exc}"))
    return parser, subparsers, missing


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parser, subparsers, missing = build_parser()
    if "--list-commands" in argv:
        for name in sorted(subparsers.choices):
            print(name)
        return 0
    command = command_token(argv)
    if command is not None and command not in subparsers.choices:
        for name, error in missing:
            print(f"errorlimit: module {name} unavailable ({error})", file=sys.stderr)
        if command == "hook":
            rest = argv[argv.index("hook") + 1:]
            event = rest[0] if rest else ""
            if event in GUARD_EVENTS:
                print(f"errorlimit {event}: hook unavailable (lib.core failed to load); denying (fail closed)",
                      file=sys.stderr)
                return 2
            return 0
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 1
    func = getattr(args, "func", None)
    if func is None:
        print(f"errorlimit: no handler for {args.command}", file=sys.stderr)
        return 1
    try:
        return int(func(args) or 0)
    except CliError as exc:
        print(f"errorlimit: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        print(f"errorlimit: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    if os.name == "nt" and not sys.flags.utf8_mode:
        sys.exit(subprocess.call([sys.executable, "-X", "utf8", str(Path(__file__).resolve()), *sys.argv[1:]]))
    sys.exit(main())
