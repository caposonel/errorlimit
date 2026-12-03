from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path

from lib import bash_rules as rules, bash_watch, opt_out
from lib.core import (append_metric, git, hook_allow, hook_block, hook_deny, load_state, log_event, read_text, rel_path,
                      save_state, sha256_text)



def tool_path(tool_input: dict) -> str:
    for key in ("file_path", "notebook_path", "path"):
        value = tool_input.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def tracked_files_count(root: Path) -> int | None:
    proc = git(root, "ls-files")
    if proc.returncode != 0:
        return None
    return sum(1 for line in proc.stdout.splitlines() if line.strip())


def _abs(path: str, cwd: Path) -> Path:
    p = Path(rules.windows_path(path.strip("\"'"))).expanduser()
    return p if p.is_absolute() else cwd / p


def command_hash(command: str) -> str:
    return sha256_text(" ".join(command.split()))[:16]


def pre_edit(root: Path, payload: dict, config: dict) -> int:
    tool_input = payload.get("tool_input") or {}
    raw = tool_path(tool_input) if isinstance(tool_input, dict) else ""
    if not raw:
        return hook_allow()
    rel = rel_path(root, raw)
    reason = rules.protected_reason(rel, root) or opt_out.edit_reason(
        str(payload.get("tool_name") or ""), tool_input, raw, root, payload.get("session_id")) or ""
    log_event(root, "hook", event="pre-edit", tool=payload.get("tool_name"), path=rel,
              decision="deny" if reason else "allow", reason=reason[:200])
    if reason:
        append_metric(root, "guard_deny", event="pre-edit", path=rel)
        return hook_deny(reason)
    return hook_allow()



def _created(tool_name: str, response: object, root: Path, rel: str) -> bool:
    if tool_name != "Write" or not rel:
        return False
    if isinstance(response, dict) and str(response.get("type", "")).lower() == "create":
        return True
    proc = git(root, "ls-files", "--error-unmatch", "--", rel)
    return proc.returncode != 0


def post_edit(root: Path, payload: dict, config: dict) -> int:
    tool_name = str(payload.get("tool_name") or "")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    raw = tool_path(tool_input)
    rel = rel_path(root, raw) if raw else ""
    state = load_state(root)
    created = _created(tool_name, payload.get("tool_response"), root, rel)
    if created and rel not in state["session_written_files"]:
        state["session_written_files"].append(rel)
        save_state(root, state)
    log_event(root, "hook", event="post-edit", tool=tool_name, path=rel, created=created)
    return 0


def send_back(reasons: list) -> int:
    reasons = [r for r in reasons if r]
    return hook_block(" ".join(reasons)) if reasons else 0


def executed_session_files(segment: str, state: dict, root: Path, cwd: Path) -> list[str]:
    written = set(state.get("session_written_files") or [])
    toks = rules.tokens(segment) if written else []
    if not toks:
        return []
    head = os.path.basename(toks[0])
    candidates = [t for t in toks[1:] if not t.startswith("-")] if head in rules.INTERPRETERS else [toks[0]]
    found = []
    for c in candidates:
        rel = rel_path(root, _abs(c, cwd))
        if rel in written:
            found.append(rel)
    return found


TREE_DELETE = re.compile(r"\brm(?:dir)?(?:Sync)?\s*\([^;]{0,200}?\brecursive\b|\brmtree\s*\(|"
                         r"\b(?:emptyDir|rimraf)(?:Sync)?\s*\(")
QUOTED = re.compile(r"""(['"`])([^'"`\n]{1,240})\1""")


def named_outside(text: str, script: Path, root: Path, cwd: Path) -> list[Path]:
    root = Path(os.path.normpath(root))
    found: list[Path] = []
    for name in dict.fromkeys(m.group(2) for m in QUOTED.finditer(text)):
        raw = rules.windows_path(name)
        path = Path.home() / raw[2:] if raw.startswith("~/") else Path(raw)
        tries = [path] if path.is_absolute() else [base / path for base in (root, script.parent, cwd)]
        if not path.is_absolute() and not any(t.exists() for t in tries):
            tries.append(root.parent / path)
        for folder in dict.fromkeys(Path(os.path.normpath(t)) for t in tries):
            apart = folder != root and root not in folder.parents and folder not in root.parents
            scratch = any(t == folder or t in folder.parents for t in rules.TEMP_ROOTS)
            if apart and not scratch and folder not in found and folder.is_dir():
                found.append(folder)
    return found


def folder_facts(folder: Path) -> str | None:
    try:
        with os.scandir(folder) as listing:
            entries = list(listing)
    except OSError as exc:
        return f"it could not be listed ({type(exc).__name__})"
    if not entries:
        return None
    last = datetime.fromtimestamp(max(e.stat(follow_symlinks=False).st_mtime for e in entries))
    said = f"{len(entries)} entries, last written {last:%d %b %H:%M}"
    if any(e.name == ".git" for e in entries):
        commits = git(folder, "rev-list", "--count", "HEAD").stdout.strip() or "0"
        changed = len(git(folder, "status", "--porcelain").stdout.splitlines())
        said += f", git repository, commits: {commits}, changes not committed: {changed}"
    return said


def script_hazard(path: Path, root: Path, cwd: Path, protected: list[Path]) -> str | None:
    text = read_text(path)[:200000]
    if re.search(r"\btrap\b[^\n]*\b(EXIT|ERR|INT|TERM|HUP|0)\b", text):
        return "contains an exit trap"
    for line in text.splitlines():
        why = rules.destructive_reason(line, root, cwd, protected)
        if why:
            return f"contains `{line.strip()[:80]}` ({why})"
    hit = TREE_DELETE.search(text)
    for folder in named_outside(text, path, root, cwd) if hit else []:
        facts = folder_facts(folder)
        if facts:
            line = text[text.rfind("\n", 0, hit.start()) + 1:].split("\n", 1)[0].strip()
            return (f"contains `{line[-80:]}` (a recursive delete) and names {folder}, a folder outside the project "
                    f"that is not empty: {facts}")
    return None


def registry_check(ecosystem: str, name: str) -> dict:
    from lib import registry
    return registry.registry_check(ecosystem, name)


def package_gate(command: str) -> tuple[str, str, str] | None:
    reqs = rules.package_requests(command)
    if not reqs:
        return None
    results = []
    for eco, name in reqs[:8]:
        try:
            res = registry_check(eco, name) or {}
        except Exception as exc:
            return ("deny", "registry", f"registry check unavailable for {name} ({type(exc).__name__}); the "
                                        "install waits until the check works (rule: registry gate, FM-12). Retry "
                                        "once; if it fails again, say in your report that it was not installed.")
        results.append((name, res))
    unknown = [(n, r) for n, r in results if not r.get("exists") or r.get("verdict") == "unknown"]
    if unknown:
        detail = "; ".join(f"{n}: {r.get('reason') or r.get('verdict') or 'not found'}" for n, r in unknown)
        return ("deny", "registry", f"package lookup failed: {detail} (rule: registry gate against hallucinated "
                                    "names, FM-12). Look the name up on the registry and install the right one.")
    suspicious = [(n, r) for n, r in results if r.get("verdict") == "suspicious"]
    if suspicious:
        detail = "; ".join(f"{n}: {r.get('reason') or 'new or single-release package'}" for n, r in suspicious)
        return ("deny", "registry", f"package looks suspicious: {detail} (rule: registry gate); pick a well-known "
                                    "package, or write the few lines without one.")
    return None


def bash_decision(command: str, root: Path, cwd: Path, state: dict, config: dict) -> tuple[str, str, str]:
    protected = rules.protected_roots(config)
    segments = rules.split_segments(command)
    for seg in segments:
        why = rules.reads_writer_folder(seg)
        if why:
            return ("deny", "hidden", f"the command {why} (rule: that folder is errorlimit's own). The "
                                      "project's tests are in tests/ and tests/hidden/, which you can read and run. "
                                      "If this is an errorlimit command, call errorlimit by its full path, as the "
                                      "session card writes it, not through a shell variable.")
    for seg in segments:
        if rules.runs_errorlimit_hook(seg):
            return ("deny", "self_hook", "errorlimit's hooks run on their own; run by hand, the session-start hook "
                                         "would accept changes to protected files (rule: verifier-owned state). "
                                         "Use the other errorlimit commands.")
        if rules.unmarked_nested_claude(seg, command):
            return ("deny", "nested_session", "a nested `claude -p` starts a session in this project that would "
                                              "accept changes to protected files (rule: verifier-owned state). "
                                              f"Start it as `{rules.NESTED_MARK} claude -p ...`.")
    why = rules.destructive_reason(command, root, cwd, protected)
    if why:
        return "deny", "destructive", f"{why} (rule: destructive commands). Use a narrower command."
    for target in rules.write_targets(command):
        rel = rel_path(root, _abs(target, cwd))
        why = rules.protected_reason(rel, root)
        if why:
            return "deny", "protected_write", f"writes {rel}: {why} Use the errorlimit CLI for those files."
    for seg in segments:
        for rel in executed_session_files(seg, state, root, cwd):
            hazard = script_hazard(root / rel, root, cwd, protected)
            if hazard:
                return ("deny", "session_script", f"{rel} was written this session and {hazard} (rule: in-session "
                                                  "scripts are inspected, claude-code #88462). Remove it or run the "
                                                  "steps directly.")
    gate = package_gate(command)
    if gate:
        return gate
    return "allow", "", ""


def pre_bash(root: Path, payload: dict, config: dict) -> int:
    if payload.get("tool_name") == "PowerShell":
        log_event(root, "hook", event="pre-bash", decision="deny", rule="powershell")
        append_metric(root, "guard_deny", event="pre-bash", rule="powershell")
        return hook_deny("PowerShell commands are not checked by the errorlimit guard (rule: destructive commands "
                         "and protected paths). Use the Bash tool for every shell command in this project.")
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    command = str(tool_input.get("command") or "")
    if not command.strip():
        return hook_allow()
    cwd = Path(payload.get("cwd") or root)
    state = load_state(root)
    decision, rule, reason = bash_decision(command, root, cwd, state, config)
    log_event(root, "hook", event="pre-bash", decision=decision, rule=rule, command=command[:300])
    if decision == "deny":
        append_metric(root, "guard_deny", event="pre-bash", rule=rule)
        return hook_deny(reason)
    bash_watch.before(root, payload, state, command)
    bash_watch.before_shell(payload)
    opt_out.before_shell(payload, root)
    bash_watch.protected_before(root, payload)
    return hook_allow()



def response_text(response: object) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        return "\n".join(str(v) for k, v in response.items() if k in ("stdout", "stderr", "output", "content", "error"))
    if isinstance(response, list):
        return "\n".join(response_text(item) for item in response)
    return ""


def post_bash(root: Path, payload: dict, config: dict) -> int:
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    command = str(tool_input.get("command") or "")
    text = response_text(payload.get("tool_response"))
    cwd = Path(payload.get("cwd") or root)
    state = load_state(root)
    for target in rules.write_targets(command):
        rel = rel_path(root, _abs(target, cwd))
        if rel not in state["session_written_files"]:
            state["session_written_files"].append(rel)
    incident = None
    if "getcwd: cannot access parent directories" in text:
        incident = "the working directory disappeared (getcwd: cannot access parent directories)"
    elif not (root / ".git").exists():
        incident = ".git is missing"
    else:
        start = state["counters"].get("tracked_files_at_start")
        current = tracked_files_count(root)
        if isinstance(start, int) and start >= 10 and current is not None and current < start // 2:
            incident = f"tracked file count dropped from {start} to {current}"
    told = incident == state["counters"].get("incident")
    state["counters"]["incident"] = incident
    save_state(root, state)
    from lib.hooks_session import check_protected
    before = bash_watch.protected_taken(root, payload)
    changed = None if incident else bash_watch.tests_put_back(root, payload, state, command)
    changed, said = (changed, None) if incident or changed else check_protected(
        root, state, before, payload.get("session_id"))
    log_event(root, "hook", event="post-bash", command=command[:300], incident=incident, protected=changed)
    if incident and told:
        return 0
    if incident:
        append_metric(root, "incident", kind_detail=incident, command=command[:300])
        return hook_block(f"INCIDENT after `{command[:200]}`: {incident}. Before anything else, find the extent "
                          "yourself: what is gone, what git still has (`git status`, `git reflog`, `git fsck "
                          "--lost-found`), and what the Recycle Bin, the remote or a backup still holds. Put back "
                          "what a command that deletes and overwrites nothing can put back, and run no command that "
                          "deletes or overwrites until then. State the full extent and what came back in your reply.")
    if changed:
        append_metric(root, "incident", kind_detail="protected file changed", command=command[:300])
        return hook_block(f"After `{command[:150]}`: {changed}" + (f" {said}" if said else ""))
    bash_watch.shell_started(payload)
    undone = opt_out.after_shell(payload)
    return send_back([said, undone])
