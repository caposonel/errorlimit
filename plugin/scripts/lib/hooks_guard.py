from __future__ import annotations

import os
import re
from pathlib import Path

from lib import bash_rules as rules, bash_watch, comment_check, design, drafts, folder_sessions, opt_out
from lib.owner_only import owner_only_reason
from lib.core import (append_ledger, append_metric, emit_json, git, hook_allow, hook_block, hook_context, hook_deny,
                      load_state, log_event, read_text, rel_path, save_state, sha256_text)

STANDING_WRITABLE = (".errorlimit/drafts/", ".errorlimit/tests_staging/")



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


def _glob_re(pattern: str) -> re.Pattern:
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out, i = out + "(?:.*/)?", i + 3
        elif pattern.startswith("**", i):
            out, i = out + ".*", i + 2
        elif pattern[i] == "*":
            out, i = out + "[^/]*", i + 1
        elif pattern[i] == "?":
            out, i = out + "[^/]", i + 1
        else:
            out, i = out + re.escape(pattern[i]), i + 1
    return re.compile("^" + out + "$")


def path_in_allowlist(rel: str, allowlist: list) -> bool:
    for entry in allowlist:
        e = str(entry).strip().strip("`").strip()
        if e.startswith("./"):
            e = e[2:]
        if not e:
            continue
        if e.endswith("/"):
            if rel == e.rstrip("/") or rel.startswith(e):
                return True
            continue
        if rel == e or rel.startswith(e + "/"):
            return True
        if any(ch in e for ch in "*?") and _glob_re(e).match(rel):
            return True
    return False



def outside_root(rel: str) -> bool:
    drive = len(rel) > 2 and rel[0].isalpha() and rel[1] == ":" and rel[2] in "/\\"
    return Path(rel).is_absolute() or drive or rel.startswith("/") or rel == ".." or rel.startswith("../")


def project_gate(state: dict) -> str | None:
    phase, size = state.get("phase"), state.get("size")
    if phase == "plan" and size != "one-sentence":
        return "plan"
    return None


def edit_decision(root: Path, state: dict, rel: str) -> tuple[str, str]:
    why = rules.protected_reason(rel)
    if why:
        return "deny", why
    if outside_root(rel):
        return "allow", ""
    gate = project_gate(state)
    staging = rel.startswith(STANDING_WRITABLE)
    if gate == "plan" and not staging and rel not in ("PLAN.md", "RESEARCH.md"):
        return ("deny", "plan not approved yet; write PLAN.md with ## Files, ## Steps, ## Test plan, "
                        "## Assumptions and run `errorlimit plan approve` first.")
    if rel == "PLAN.md" and (root / "PLAN.approved.md").exists() and state.get("phase") != "plan":
        return ("deny", "PLAN.md is frozen once PLAN.approved.md exists (rule: approved plan); a plan change "
                        "needs the owner to run `errorlimit state set phase plan --reason ...`.")
    allowlist = state.get("allowlist") or []
    if allowlist and not staging and not path_in_allowlist(rel, allowlist):
        return "note", f"{rel} is outside the approved plan's file list (PLAN.approved.md); review it with the diff"
    return "allow", ""


def note_outside_plan(root: Path, state: dict, rel: str, note: str) -> None:
    seen = state["counters"].get("outside_plan") or {}
    if "files" not in seen or seen.get("brief") != state.get("brief_id"):
        seen = {"brief": state.get("brief_id"), "files": []}
    if rel not in seen["files"]:
        seen["files"].append(rel)
        state["counters"]["outside_plan"] = seen
        save_state(root, state)
        append_ledger(root, state.get("phase"), note.replace(" file list (PLAN.approved.md)", ""))


def pre_edit(root: Path, payload: dict, config: dict) -> int:
    tool_input = payload.get("tool_input") or {}
    raw = tool_path(tool_input) if isinstance(tool_input, dict) else ""
    if not raw:
        return hook_allow()
    rel = rel_path(root, raw)
    state = load_state(root)
    decision, reason = edit_decision(root, state, rel)
    if decision == "note":
        note_outside_plan(root, state, rel, reason)
        decision = "allow"
    if decision == "allow":
        why = opt_out.edit_reason(str(payload.get("tool_name") or ""), tool_input, raw, root)
        found = [] if why else comment_check.added_comments(str(payload.get("tool_name") or ""), tool_input, root / rel, root)
        if why or found:
            decision, reason = "deny", why or comment_check.deny_reason(rel, found)
    log_event(root, "hook", event="pre-edit", tool=payload.get("tool_name"), path=rel,
              decision=decision, reason=reason[:200])
    if decision == "deny":
        append_metric(root, "guard_deny", event="pre-edit", path=rel)
        return hook_deny(reason)
    return hook_allow()



def _lines(text: str) -> int:
    if not text:
        return 0
    return text.count("\n") + (0 if text.endswith("\n") else 1)


def edit_delta(tool_name: str, tool_input: dict) -> tuple[int, int]:
    if tool_name == "MultiEdit":
        added = removed = 0
        for edit in tool_input.get("edits") or []:
            if isinstance(edit, dict):
                added += _lines(str(edit.get("new_string") or ""))
                removed += _lines(str(edit.get("old_string") or ""))
        return added, removed
    if tool_name == "Write":
        return _lines(str(tool_input.get("content") or "")), 0
    if tool_name == "NotebookEdit":
        return _lines(str(tool_input.get("new_source") or "")), 0
    return _lines(str(tool_input.get("new_string") or "")), _lines(str(tool_input.get("old_string") or ""))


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
    added, removed = edit_delta(tool_name, tool_input)
    append_metric(root, "edit", tool=tool_name, file=rel, added=added, removed=removed)
    state = load_state(root)
    created = _created(tool_name, payload.get("tool_response"), root, rel)
    if created and rel not in state["session_written_files"]:
        state["session_written_files"].append(rel)
    folder_sessions.edited(state, payload.get("session_id"), rel, bash_watch._blob(root, rel) if rel else None)
    counters = state.setdefault("counters", {})
    counters["edit_seq"] = int(counters.get("edit_seq") or 0) + 1
    if counters.get("edits_session") != payload.get("session_id"):
        counters.update({"edits_per_file": {}, "edits_session": payload.get("session_id")})
    limit = int(config.get("repeat_edit_file_limit") or 0)
    if limit > 0 and rel and not (rel.startswith(".errorlimit/") or rel.endswith(".md") or Path(rel).is_absolute()):
        per_file = counters.setdefault("edits_per_file", {})
        per_file[rel] = n = int(per_file.get(rel) or 0) + 1
        if n % limit == 0:
            append_metric(root, "loop", file=rel, edits=n, brief_id=state.get("brief_id"))
    save_state(root, state)
    log_event(root, "hook", event="post-edit", tool=tool_name, path=rel, added=added, removed=removed,
              created=created)
    path = Path(raw) if raw and Path(raw).is_absolute() else root / rel
    found = drafts.guarded(root, "post-edit", drafts.after_write, root, [path]) if raw else None
    looked, seen = design.guarded(root, "post-edit", design.after_write, root, [path]) if raw else (None, None)
    return send_back([found, looked], seen)


def send_back(reasons: list, seen: str | None) -> int:
    reasons = [r for r in reasons if r]
    if reasons:
        return hook_block(" ".join(reasons + [seen] if seen else reasons))
    return hook_context(seen, "PostToolUse") if seen else 0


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


def script_hazard(path: Path, root: Path, cwd: Path, protected: list[Path]) -> str | None:
    text = read_text(path)[:200000]
    if re.search(r"\btrap\b[^\n]*\b(EXIT|ERR|INT|TERM|HUP|0)\b", text):
        return "contains an exit trap"
    for line in text.splitlines():
        why = rules.destructive_reason(line, root, cwd, protected)
        if why:
            return f"contains `{line.strip()[:80]}` ({why})"
    return None


def repeat_state(state: dict, command: str) -> tuple[int, str, int]:
    counters = state.setdefault("counters", {})
    repeats = counters.setdefault("repeats", {})
    seq = int(counters.get("edit_seq") or 0)
    h = command_hash(command)
    entry = repeats.get(h)
    if isinstance(entry, dict) and int(entry.get("edit_seq", seq)) == seq:
        return int(entry.get("n") or 0), h, seq
    if isinstance(entry, int):
        return entry, h, seq
    return 0, h, seq


def repeat_reason(state: dict, command: str, config: dict) -> str | None:
    if rules.is_read_only(command):
        return None
    n, _, _ = repeat_state(state, command)
    limit = int(config.get("repeat_limit") or 3)
    if n >= limit:
        return (f"this exact command already ran {n} times with no edit in between (rule: repetition limit "
                f"{limit}, FM-18 loops). Change the approach, edit something first, or ask the owner.")
    return None


def note_repeat(root: Path, state: dict, command: str) -> None:
    if rules.is_read_only(command):
        return
    n, h, seq = repeat_state(state, command)
    repeats = state["counters"]["repeats"]
    repeats[h] = {"n": n + 1, "edit_seq": seq, "cmd": " ".join(command.split())[:80]}
    for stale in list(repeats)[:-200]:
        repeats.pop(stale, None)
    save_state(root, state)


def registry_check(ecosystem: str, name: str) -> dict:
    from lib import verify  # noqa: WPS433 (optional module)
    return verify.registry_check(ecosystem, name)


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
                                        "install waits until the check works (rule: registry gate, FM-12). Tell "
                                        "the owner.")
        results.append((name, res))
    unknown = [(n, r) for n, r in results if not r.get("exists") or r.get("verdict") == "unknown"]
    if unknown:
        detail = "; ".join(f"{n}: {r.get('reason') or r.get('verdict') or 'not found'}" for n, r in unknown)
        return ("deny", "registry", f"package lookup failed: {detail} (rule: registry gate against hallucinated "
                                    "names, FM-12). Check the spelling on the registry or ask the owner.")
    suspicious = [(n, r) for n, r in results if r.get("verdict") == "suspicious"]
    if suspicious:
        detail = "; ".join(f"{n}: {r.get('reason') or 'new or single-release package'}" for n, r in suspicious)
        return ("deny", "registry", f"package looks suspicious: {detail} (rule: registry gate); pick a well-known "
                                    "package or tell the owner.")
    return None


def bash_decision(command: str, root: Path, cwd: Path, state: dict, config: dict) -> tuple[str, str, str]:
    protected = rules.protected_roots(config)
    segments = rules.split_segments(command)
    for seg in segments:
        why = rules.reads_writer_folder(seg)
        if why:
            return ("deny", "hidden", f"the command {why} (rule: the test writer's folders are errorlimit's own). The "
                                      "tests it wrote are in tests/ and tests/hidden/, which you can read and run. "
                                      "Review findings are readable. If this is an errorlimit command, call errorlimit "
                                      "by its full path, as the skills and the session card write it, not through a "
                                      "shell variable.")
    if rules.STATE_OVERRIDE_RE.search(command):
        return ("deny", "state_override", "phase and brief fields move forward only through `brief finalize`, "
                                          "`plan approve` and `verify` (rule: verifier-owned state). The owner "
                                          "can override from their own terminal.")
    if rules.CONFIG_SET_RE.search(command) and state.get("phase") != "idle":
        return ("deny", "config_set", f"`errorlimit config set` runs only in phase idle (now {state.get('phase')}): the "
                                      "gates do not change in the middle of a task (rule: verifier-owned state). "
                                      "Finish or accept the current brief first; the owner can run it from a terminal.")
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
        return "deny", "destructive", f"{why} (rule: destructive commands). Use a narrower command or ask the owner."
    for target in rules.write_targets(command):
        rel = rel_path(root, _abs(target, cwd))
        why = rules.protected_reason(rel)
        if why:
            return "deny", "protected_write", f"writes {rel}: {why} Use the errorlimit CLI for those files."
        verdict, why = edit_decision(root, state, rel)
        if verdict == "deny":
            return "deny", "gate_write", f"writes {rel}: {why}"
    for seg in segments:
        for rel in executed_session_files(seg, state, root, cwd):
            hazard = script_hazard(root / rel, root, cwd, protected)
            if hazard:
                return ("deny", "session_script", f"{rel} was written this session and {hazard} (rule: in-session "
                                                  "scripts are inspected, claude-code #88462). Remove it or run the "
                                                  "steps directly.")
    why = repeat_reason(state, command, config)
    if why:
        return "deny", "repetition", why
    gate = package_gate(command)
    if gate:
        return gate
    why = owner_only_reason(command)
    if why:
        return "deny", "owner_only", why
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
    note_repeat(root, state, command)
    bash_watch.before(root, payload, state, command)
    comment_check.before_shell(payload)
    opt_out.before_shell(payload, root)
    return hook_allow()



def response_text(response: object) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, dict):
        return "\n".join(str(v) for k, v in response.items() if k in ("stdout", "stderr", "output", "content", "error"))
    if isinstance(response, list):
        return "\n".join(response_text(item) for item in response)
    return ""


def response_exit_code(response: object) -> int | None:
    if isinstance(response, dict):
        for key in ("exit_code", "exitCode", "returncode", "code"):
            if isinstance(response.get(key), int):
                return response[key]
        if response.get("interrupted") is True:
            return 130
    return None


def post_bash(root: Path, payload: dict, config: dict) -> int:
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    command = str(tool_input.get("command") or "")
    response = payload.get("tool_response")
    text = response_text(response)
    cwd = Path(payload.get("cwd") or root)
    append_metric(root, "bash", hash=command_hash(command), exit_code=response_exit_code(response),
                  chars=len(command))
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
    save_state(root, state)
    from lib.hooks_session import check_protected
    changed = None if incident else bash_watch.tests_put_back(root, payload, state, command) or check_protected(root, state)
    log_event(root, "hook", event="post-bash", command=command[:300], incident=incident, protected=changed)
    if incident:
        append_metric(root, "incident", kind_detail=incident, command=command[:300])
        reason = (f"INCIDENT: {incident}. Stop immediately, run no further commands, and tell the owner the "
                  f"last command was: {command[:200]}")
        return emit_json({"continue": False, "stopReason": reason, "decision": "block", "reason": reason})
    if changed:
        append_metric(root, "incident", kind_detail="protected file changed", command=command[:300])
        return hook_block(f"After `{command[:150]}`: {changed}")
    bypass = bash_watch.after(root, payload, state, command)
    started = comment_check.shell_started(payload)
    draft = drafts.guarded(root, "post-bash", drafts.after_shell, root, started) if started else None
    looked, seen = design.guarded(root, "post-bash", design.after_shell, root, started) if started else (None, None)
    found = comment_check.shell_added(payload, root)
    if found:
        append_metric(root, "guard_deny", event="post-bash", rule="new_comment")
    undone = opt_out.after_shell(payload)
    return send_back([bypass, comment_check.shell_reason(found) if found else "", draft, looked, undone], seen)
