from __future__ import annotations

import copy
import datetime as _dt
import hashlib
import importlib
import json
import os
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any, Callable
from lib.integrity import _retry, finish_write

STATE_DIR = ".errorlimit"
CONFIG_FILE = "config.json"
STATE_FILE = "state.json"
LOG_FILE = "log.jsonl"
METRICS_FILE = "metrics.jsonl"

DEFAULT_CONFIG: dict[str, Any] = {"stop_holds": ["integrity", "draft"]}
FIXED = {"protected_roots": ["~", "/", "/mnt/c"]}
DEFAULT_STATE: dict[str, Any] = {"session_written_files": [], "counters": {}}


class CliError(Exception):
    pass



def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def sha256_file(path: Path) -> str | None:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def atomic_write(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        finish_write(tmp, path, text)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_text(path: Path, default: str = "") -> str:
    try:
        return Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return default


def read_json(path: Path, default: Any = None) -> Any:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return default


def write_json(path: Path, data: Any) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def _append_jsonl(path: Path, obj: dict) -> bool:
    try:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(line)
        return True
    except (OSError, TypeError, ValueError):
        return False


def deep_merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def git(root: Path, *args: str, env: dict | None = None) -> "subprocess.CompletedProcess[str]":
    cmd = ["git", *args]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0", **(env or {})}
    try:
        proc = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=env, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        proc = subprocess.CompletedProcess(cmd, 127, "", f"git unavailable: {exc}")
    return proc



def project_root(start: str | None = None) -> Path:
    base = Path(start).expanduser() if start else Path.cwd()
    try:
        base = base.resolve()
    except OSError:
        base = base.absolute()
    if base.is_file():
        base = base.parent
    for candidate in (base, *base.parents):
        if (candidate / STATE_DIR / CONFIG_FILE).is_file():
            return candidate
    proc = git(base, "rev-parse", "--show-toplevel") if base.is_dir() else None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        return Path(proc.stdout.strip()).resolve()
    return base


def is_initialized(root: Path) -> bool:
    return (Path(root) / STATE_DIR / CONFIG_FILE).is_file()


def main_folder(root: Path) -> Path:
    root = Path(root)
    return root.parents[2] if root.parent.name == "worktrees" and root.parent.parent.name == ".claude" else root


def load_rules_file(root: Path, rel: Path) -> tuple[dict | None, Path]:
    home = Path(root)
    if not (home / rel).is_file():
        home = main_folder(home)
    if not (home / rel).is_file():
        return None, home
    try:
        data = json.loads(read_text(home / rel))
    except ValueError as exc:
        raise CliError(f"{home / rel} is not valid JSON: {exc}")
    return (data if isinstance(data, dict) else None), home


def effective_config(data: Any) -> dict:
    return deep_merge(deep_merge(DEFAULT_CONFIG, data if isinstance(data, dict) else {}), FIXED)


def load_config(root: Path) -> dict:
    return effective_config(read_json(Path(root) / STATE_DIR / CONFIG_FILE, {}))


def load_state(root: Path) -> dict:
    path = Path(root) / STATE_DIR / STATE_FILE
    try:
        data = {**json.loads(_retry(path.read_text, "utf-8-sig"))}
    except FileNotFoundError:
        data = {}
    except (OSError, ValueError, TypeError) as exc:
        raise CliError(f"{path} cannot be read ({type(exc).__name__}: {exc}); it was left as it is.") from exc
    return deep_merge(DEFAULT_STATE, data)


def save_state(root: Path, state: dict) -> None:
    write_json(Path(root) / STATE_DIR / STATE_FILE, state)


def log_event(root: Path, kind: str, **fields: Any) -> None:
    _append_jsonl(Path(root) / STATE_DIR / LOG_FILE, {"ts": now_iso(), "kind": kind, **fields})


def append_metric(root: Path, kind: str, **fields: Any) -> None:
    _append_jsonl(Path(root) / STATE_DIR / METRICS_FILE, {"ts": now_iso(), "kind": kind, **fields})


def rel_path(root: Path, path: str | Path) -> str:
    p = Path(str(path)).expanduser()
    if not p.is_absolute():
        p = Path(root) / p
    try:
        resolved = p.resolve(strict=False)
    except (OSError, RuntimeError):
        resolved = p
    try:
        return resolved.relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()



def clip_reason(text: str, limit: int = 600) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def emit_json(obj: dict) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def hook_allow() -> int:
    return 0


def hook_deny(reason: str, limit: int = 600) -> int:
    return emit_json({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                             "permissionDecisionReason": clip_reason(reason, limit)}})


def hook_ask(reason: str) -> int:
    return emit_json({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "ask",
                                             "permissionDecisionReason": clip_reason(reason)}})


def hook_block(reason: str) -> int:
    return emit_json({"decision": "block", "reason": clip_reason(reason, 2000)})


def hook_context(text: str, event: str) -> int:
    return emit_json({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text[:9000]}})


def read_hook_input() -> dict:
    try:
        raw = sys.stdin.read()
    except (OSError, ValueError):
        return {}
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}



def resolve_root(args: Any) -> Path:
    return project_root(getattr(args, "project", None))


def output(args: Any, data: dict, text: str = "") -> None:
    if getattr(args, "json", False):
        print(json.dumps(data, indent=2, ensure_ascii=False, default=str))
    elif text:
        print(text)


HOOK_HANDLERS: dict[str, tuple[str, str]] = {
    "session-start": ("hooks_session", "session_start"),
    "user-prompt": ("hooks_prompt", "user_prompt"),
    "pre-bash": ("hooks_guard", "pre_bash"),
    "pre-edit": ("hooks_guard", "pre_edit"),
    "post-edit": ("hooks_guard", "post_edit"),
    "post-bash": ("hooks_guard", "post_bash"),
    "pre-ask": ("ask", "pre_ask"),
    "pre-start": ("hooks_prompt", "before_start"),
    "post-start": ("hooks_prompt", "after_start"),
    "stop": ("hooks_session", "stop"),
    "session-end": ("hooks_session", "session_end"),
}
GUARD_EVENTS = frozenset({"pre-bash", "pre-edit"})


def cmd_hook(args: Any) -> int:
    event = args.event
    payload = read_hook_input()
    start = getattr(args, "project", None) or payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR")
    root = project_root(start)
    if event == "post-bash" and not is_initialized(root):
        importlib.import_module("lib.bash_watch").config_back(root, payload)
    if not is_initialized(root):
        return int(importlib.import_module("lib.everywhere").run(event, payload, root) or 0)
    if event in GUARD_EVENTS and not payload:
        log_event(root, "hook_error", event=event, error="empty or unreadable hook input")
        return hook_deny(f"the {event} hook received no readable input; rule: guards fail closed. "
                         "Report this to the owner.")
    spec = HOOK_HANDLERS.get(event)
    if spec is None:
        log_event(root, "hook", event=event, decision="ignored", reason="unknown event")
        return 0
    try:
        module = importlib.import_module(f"lib.{spec[0]}")
        return int(getattr(module, spec[1])(root, payload, load_config(root)) or 0)
    except Exception as exc:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        where = f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
        path = getattr(exc, "filename", None)
        log_event(root, "hook_error", event=event, error=f"{type(exc).__name__}: {exc}"[:500], where=where, path=path)
        if event in GUARD_EVENTS:
            return hook_deny(f"hook error ({type(exc).__name__}: {exc}) in {event} at {where}; rule: guards fail "[:700]
                             + "closed. Report the error to the owner.")
        if event in ("stop", "post-bash") and not payload.get("stop_hook_active"):
            on = f" on {Path(path).name}" if path else ""
            return hook_block(f"hook error ({type(exc).__name__}{on} at {where}) in the {event} hook, so nothing was "
                              "checked. Report the error to the owner.")
        return 0


def register(subparsers: Any, common: Callable[[Any], Any]) -> None:
    from lib import cli_register
    cli_register.register(subparsers, common)
