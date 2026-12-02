from __future__ import annotations

import json
import shlex
from pathlib import Path

from lib import core
from lib.bash_self import PYTHON

COMMAND_KEYS = ("test_command", "hidden_test_command", "typecheck_command", "lint_command")
STATE_KEY = "approved_commands"
OPERATORS = (";", "&", "|", ">", "<", "`", "$", "\n", "\r")
RUNNERS = {
    "test": (("python", "-m", "pytest"), ("python", "-m", "unittest"), ("pytest",), ("npm", "test"), ("pnpm", "test"),
             ("yarn", "test"), ("npx", "vitest"), ("npx", "jest"), ("go", "test"), ("cargo", "test")),
    "typecheck": (("mypy",), ("pyright",), ("tsc",), ("npx", "tsc"), ("python", "-m", "mypy"), ("go", "vet")),
    "lint": (("ruff",), ("eslint",), ("npx", "eslint"), ("python", "-m", "ruff"), ("npm", "run", "lint"),
             ("cargo", "clippy")),
}
HIDDEN = "tests/hidden"
EXCLUDE_FLAGS = ("--ignore", "--extend-exclude", "--ignore-pattern")


def shape_problem(key: str, value: str) -> str | None:
    if not value.strip():
        return None
    op = next((c for c in OPERATORS if c in value), None)
    if op:
        return f"it has the shell operator {op!r}"
    try:
        toks = shlex.split(value.replace("\\", "/"))
    except ValueError:
        return "it cannot be read as one command (unbalanced quotes)"
    kind = {"test_command": "test", "hidden_test_command": "test", "typecheck_command": "typecheck",
            "lint_command": "lint"}[key]
    words = ["python" if PYTHON.match(t) else t for t in toks]
    runner = next((r for r in RUNNERS[kind] if tuple(words[:len(r)]) == r), None)
    if runner is None:
        return "it is not a known runner (" + ", ".join(" ".join(r) for r in RUNNERS[kind]) + ")"
    args = toks[len(runner):]
    if key == "hidden_test_command":
        paths = [a for a in args if not a.startswith("-")]
        if not paths or any(a != HIDDEN and not a.startswith(HIDDEN + "/") for a in paths):
            return "a hidden test command names only tests/hidden paths"
        return None
    ignores = {i for i, a in enumerate(args)
               if a in {f"{f}={HIDDEN}" for f in EXCLUDE_FLAGS} or (a == HIDDEN and i and args[i - 1] in EXCLUDE_FLAGS)}
    if any(HIDDEN in a and i not in ignores for i, a in enumerate(args)):
        return "it names tests/hidden, which only the hidden test command may run"
    pytest_ignores = [i for i in ignores if args[i].startswith("--ignore=") or args[i - 1] == "--ignore"]
    if key == "test_command" and runner[-1] == "pytest" and not pytest_ignores:
        return "a pytest test command needs --ignore=tests/hidden, or the hidden tests run in the visible output"
    return None


def command_values(cfg: dict) -> dict[str, str]:
    return {key: str(cfg.get(key) or "") for key in COMMAND_KEYS}


def unapproved(root: Path, cfg: dict) -> list[str]:
    approved = core.load_state(root).get(STATE_KEY)
    if not isinstance(approved, dict):
        return []
    defaults = command_values(core.DEFAULT_CONFIG)
    return [k for k, v in command_values(cfg).items() if approved.get(k, defaults.get(k)) != v and shape_problem(k, v)]


def start_record(root: Path, state: dict) -> None:
    if not isinstance(state.get(STATE_KEY), dict):
        state[STATE_KEY] = command_values(core.load_config(root))


def refusals(root: Path, cfg: dict, keys: list[str]) -> list[str]:
    approved = core.load_state(root).get(STATE_KEY) or {}
    values = command_values(cfg)
    return [f"{k} changed to {json.dumps(values.get(k, ''))}, so errorlimit did not run it: "
            f"{shape_problem(k, values.get(k, ''))} (rule: only recognised commands run). Set it back to "
            f"{json.dumps(approved.get(k, ''))} or to a plain runner command." for k in keys]
