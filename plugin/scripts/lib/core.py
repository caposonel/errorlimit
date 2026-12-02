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
from lib.privacy import DEFAULT_PRIVATE_PATHS
from lib.critic_defaults import FIXED, REVIEW_DEFAULTS
from lib.integrity import _retry, finish_write

STATE_DIR = ".errorlimit"
CONFIG_FILE = "config.json"
STATE_FILE = "state.json"
LOG_FILE = "log.jsonl"
METRICS_FILE = "metrics.jsonl"
LEDGER_FILE = "ledger.jsonl"
PROGRESS_FILE = "PROGRESS.md"
FEATURES_FILE = "features.json"
LAST_VERIFICATION_FILE = "last_verification.md"

PHASES = ("idle", "brief", "plan", "build", "verify", "accept")
SIZES = ("one-sentence", "feature", "project")

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = PLUGIN_ROOT / "templates"

DEFAULT_CONFIG: dict[str, Any] = {
    "test_command": "python3 -m pytest -q tests",
    "hidden_test_command": "python3 -m pytest -q tests/hidden",
    "typecheck_command": "",
    "lint_command": "",
    "suites_together": False,
    "stop_holds": ["integrity", "verify", "handoff", "draft", "pages"],
    "review": copy.deepcopy(REVIEW_DEFAULTS),
    "private_paths": list(DEFAULT_PRIVATE_PATHS),
    "vault_path": "",
    "invariants": [],
}

DEFAULT_STATE: dict[str, Any] = {
    "phase": "idle",
    "size": None,
    "brief_id": None,
    "brief_hash": None,
    "plan_critiqued": False,
    "allowlist": [],
    "session_written_files": [],
    "counters": {"stop_blocks": 0, "repeats": {}, "tracked_files_at_start": None,
                 "edits_per_file": {}},
    "last_review_commit": None,
    "last_verification": None,
}

STANDING_RULES = (
    "Evidence, not claims: report only what `errorlimit verify` recorded; label the rest unverified.",
    "No edits to protected files (tests/, BRIEF.md, PLAN.approved.md, features.json, PROGRESS.md, "
    ".errorlimit/); if a test seems wrong, stop and say so.",
    "Status: only the card `errorlimit status` prints (changed / verified / unverified / open items / next step), "
    "verbatim, never from memory.",
)

PROGRESS_HEADER = (
    "# PROGRESS\n\n"
    "Append-only ledger written by `errorlimit ledger`; do not edit by hand.\n"
    "Format: `- <ISO time> | session=<id> | phase=<phase> | brief=<id> | features=<passed>/<total> "
    "| verification=<summary> | findings=<open> | next=<step> | note=<text>`\n\n"
)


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
        raise CliError(f"{path} cannot be read ({type(exc).__name__}: {exc}); it was left as it is. The owner runs "
                       "`errorlimit state repair --reason ...` in a terminal if it stays so.") from exc
    state = deep_merge(DEFAULT_STATE, data)
    if state.get("phase") == "review":
        state["phase"] = "accept"
    return state


def save_state(root: Path, state: dict) -> None:
    write_json(Path(root) / STATE_DIR / STATE_FILE, state)


def log_event(root: Path, kind: str, **fields: Any) -> None:
    _append_jsonl(Path(root) / STATE_DIR / LOG_FILE, {"ts": now_iso(), "kind": kind, **fields})


def append_metric(root: Path, kind: str, **fields: Any) -> None:
    _append_jsonl(Path(root) / STATE_DIR / METRICS_FILE, {"ts": now_iso(), "kind": kind, **fields})


def set_phase(root: Path, state: dict, phase: str, reason: str, **extra: Any) -> dict:
    if phase not in PHASES:
        raise CliError(f"unknown phase {phase!r}; expected one of {', '.join(PHASES)}")
    previous = state.get("phase")
    state["phase"] = phase
    state.update(extra)
    save_state(root, state)
    log_event(root, "phase", **{"from": previous, "to": phase, "reason": reason})
    return state



def load_features(root: Path) -> dict:
    data = read_json(Path(root) / FEATURES_FILE, None)
    if not isinstance(data, dict) or not isinstance(data.get("features"), list):
        return {"schema": "errorlimit.features/1", "features": []}
    return data


def save_features(root: Path, data: dict) -> None:
    write_json(Path(root) / FEATURES_FILE, data)


def features_counts(root: Path) -> tuple[int, int]:
    feats = load_features(root)["features"]
    passed = sum(1 for f in feats if isinstance(f, dict) and f.get("passes") is True)
    return passed, len(feats)


def open_findings(root: Path) -> tuple[int, int]:
    try:
        runs = sorted((p for p in (Path(root) / STATE_DIR / "review").iterdir() if (p / "findings.json").is_file()),
                      key=lambda p: p.stat().st_mtime)
    except OSError:
        runs = []
    hooks = importlib.import_module("lib.hooks_session")
    n = len(hooks.open_promoted(runs[-1])) if runs else 0
    last = load_state(root).get("last_review") or {}
    if not n or last.get("run_id") != runs[-1].name or not last.get("fp"):
        return n, 0
    if hooks.work_fingerprint(root) == last["fp"] or (last.get("tree") and
                                                       last["tree"] == importlib.import_module("lib.review").work_tree(root)):
        return n, 0
    return 0, n


def verification_summary(state: dict) -> str:
    last = state.get("last_verification")
    if not isinstance(last, dict):
        return "none"
    return str(last.get("summary") or ("pass" if last.get("ok") else "fail"))


def _field(value: Any) -> str:
    text = "-" if value in (None, "") else str(value)
    return " ".join(text.replace("|", "/").split())


def format_progress_line(entry: dict) -> str:
    parts = [
        entry["ts"], f"session={_field(entry.get('session_id'))}", f"phase={_field(entry.get('phase'))}",
        f"brief={_field(entry.get('brief_id'))}",
        f"features={entry.get('features_passed', 0)}/{entry.get('features_total', 0)}",
        f"verification={_field(entry.get('verification'))}", f"findings={_field(entry.get('open_findings'))}",
        f"next={_field(entry.get('next'))}",
    ]
    if entry.get("note"):
        parts.append(f"note={_field(entry['note'])}")
    return "- " + " | ".join(parts)


def last_progress_entry(root: Path) -> dict | None:
    for line in reversed(read_text(Path(root) / PROGRESS_FILE).splitlines()):
        if line.startswith("- ") and " | phase=" in line:
            parts = [p.strip() for p in line[2:].split(" | ")]
            entry: dict[str, Any] = {"ts": parts[0], "raw": line}
            for part in parts[1:]:
                key, _, value = part.partition("=")
                entry[key] = value
            return entry
    return None


def append_ledger(root: Path, phase: str, note: str, **fields: Any) -> None:
    root = Path(root)
    state = load_state(root)
    passed, total = features_counts(root)
    findings_given = fields.pop("open_findings", None)
    entry: dict[str, Any] = {
        "ts": now_iso(),
        "session_id": fields.pop("session_id", None) or os.environ.get("CLAUDE_SESSION_ID") or "-",
        "phase": phase,
        "brief_id": fields.pop("brief_id", None) or state.get("brief_id"),
        "features_passed": passed,
        "features_total": total,
        "verification": fields.pop("verification", None) or verification_summary(state),
        "open_findings": open_findings(root)[0] if findings_given is None else findings_given,
        "next": fields.pop("next", None) or fields.pop("next_step", None) or "-",
        "note": note,
    }
    entry.update(fields)
    _append_jsonl(root / STATE_DIR / LEDGER_FILE, entry)
    progress = root / PROGRESS_FILE
    text = read_text(progress) or PROGRESS_HEADER
    if not text.endswith("\n"):
        text += "\n"
    atomic_write(progress, text + format_progress_line(entry) + "\n")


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


def require_initialized(root: Path) -> None:
    if not is_initialized(root):
        raise CliError(f"{root} is not an errorlimit project; run `errorlimit init` there first.")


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
    "pre-clear": ("handoff", "pre_clear"),
    "pre-message": ("handoff", "pre_message"),
    "pre-ask": ("ask", "pre_ask"),
    "post-message": ("goal_wait", "post_message"),
    "stop": ("hooks_session", "stop"),
    "session-end": ("hooks_session", "session_end"),
    "subagent-stop": ("hooks_session", "subagent_stop"),
}
GUARD_EVENTS = frozenset({"pre-bash", "pre-edit", "pre-clear"})


def cmd_hook(args: Any) -> int:
    event = args.event
    payload = read_hook_input()
    start = getattr(args, "project", None) or payload.get("cwd") or os.environ.get("CLAUDE_PROJECT_DIR")
    root = project_root(start)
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
                             + "closed. Run `errorlimit status` and report the error to the owner.")
        if event in ("stop", "post-bash") and not payload.get("stop_hook_active"):
            on = f" on {Path(path).name}" if path else ""
            return hook_block(f"hook error ({type(exc).__name__}{on} at {where}) in the {event} hook, so nothing was "
                              "checked or verified. Run `errorlimit status` and report the error to the owner.")
        return 0


def register(subparsers: Any, common: Callable[[Any], Any]) -> None:
    from lib import cli_register
    cli_register.register(subparsers, common)
