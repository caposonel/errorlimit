from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from lib import integrity
from lib.core import (DEFAULT_STATE, STATE_DIR, TEMPLATES_DIR, CliError, _append_jsonl, atomic_write, git, is_initialized,
                      load_config, load_state, log_event, now_iso, output, read_json, read_text, resolve_root,
                      sha256_file, write_json)

MAPPING = {"gitignore": ".gitignore", "settings.json": ".claude/settings.json",
           "config.json": ".errorlimit/config.json", "vocabulary.md": ".claude/vocabulary.md",
           "gitattributes": ".gitattributes"}
SUBDIRS = ("review", "tests_staging", "drafts", "templates")


def destination(rel: str) -> str:
    if rel in MAPPING:
        return MAPPING[rel]
    if "/" not in rel and rel.endswith(".template.md"):
        return f".errorlimit/templates/{rel}"
    return rel


RETIRED_ASK_RULES = {"Bash(git push)", "Bash(git push *)", "Bash(docker)", "Bash(docker *)", "Bash(docker-compose *)",
                     "Bash(psql *)", "Bash(mysql *)", "Bash(mongosh *)", "Bash(sqlite3 *)", "Bash(redis-cli *)",
                     "Bash(kubectl *)", "Bash(terraform *)", "Bash(helm *)", "Bash(*deploy*)",
                     "Bash(*errorlimit.py* config set *_command*)", "Bash(*errorlimit.py* config set *.command*)"}


def merge_settings(template_text: str, dest: Path, force: bool) -> str:
    template = json.loads(template_text)
    if not dest.exists() or force:
        atomic_write(dest, template_text)
        return "written"
    existing = read_json(dest, None)
    if not isinstance(existing, dict):
        raise CliError(f"{dest} is not valid JSON; fix it or move it aside, then rerun init")
    merged = copy.deepcopy(existing)
    perms = merged.setdefault("permissions", {})
    if not isinstance(perms, dict):
        raise CliError(f"{dest}: `permissions` is not an object")
    for key in ("deny", "ask", "allow"):
        have = list(perms.get(key)) if isinstance(perms.get(key), list) else []
        if key == "ask":
            have = [r for r in have if r not in RETIRED_ASK_RULES]
        for rule in (template.get("permissions") or {}).get(key, []):
            if rule not in have:
                have.append(rule)
        if have:
            perms[key] = have
        elif key == "ask" and perms.get(key):
            del perms[key]
    for key, value in template.items():
        if key != "permissions" and key not in merged:
            merged[key] = value
    if merged == existing:
        return "unchanged"
    write_json(dest, merged)
    return "merged"


def merge_gitignore(template_text: str, dest: Path) -> str:
    wanted = [l.rstrip() for l in template_text.splitlines() if l.strip()]
    if not dest.exists():
        atomic_write(dest, "\n".join(wanted) + "\n")
        return "written"
    existing = read_text(dest)
    have = {l.strip() for l in existing.splitlines()}
    missing = [l for l in wanted if l.strip() not in have and not l.startswith("#")]
    if not missing:
        return "unchanged"
    sep = "" if existing.endswith("\n") or not existing else "\n"
    atomic_write(dest, existing + sep + "# errorlimit\n" + "\n".join(missing) + "\n")
    return "merged"


def write_config(template_text: str, dest: Path, test_cmd: str | None, force: bool,
                 hidden_cmd: str | None = None, lint_cmd: str | None = None) -> str:
    wanted = {"test_command": test_cmd} if test_cmd else {}
    if hidden_cmd is not None and test_cmd:
        wanted["hidden_test_command"] = hidden_cmd
    if lint_cmd:
        wanted["lint_command"] = lint_cmd
    if dest.exists() and not force:
        if not wanted:
            return "unchanged"
        data = read_json(dest, None)
        if not isinstance(data, dict):
            raise CliError(f"{dest} is not valid JSON")
        if all(data.get(k) == v for k, v in wanted.items()):
            return "unchanged"
        data.update(wanted)
        write_json(dest, data)
        return "updated"
    data = json.loads(template_text)
    data.update(wanted)
    write_json(dest, data)
    return "written"


def cmd_init(args: Any) -> int:
    root = resolve_root(args)
    if not root.is_dir():
        raise CliError(f"{root} is not a directory")
    if not TEMPLATES_DIR.is_dir():
        raise CliError(f"plugin templates missing at {TEMPLATES_DIR}")
    force = bool(getattr(args, "force", False))
    first_init = not is_initialized(root)
    test_cmd, hidden_cmd, lint_cmd, detection = getattr(args, "test_cmd", None), None, None, None
    if getattr(args, "detect", False):
        from lib.init_detect import detect_tests, lint_command
        detection = detect_tests(root)
        if not test_cmd and detection["proposal"]:
            test_cmd = detection["proposal"]["test_command"]
            hidden_cmd = detection["proposal"]["hidden_test_command"]
        if first_init or force:
            lint_cmd = lint_command(detection)
    report: dict[str, str] = {}
    config_template = read_text(TEMPLATES_DIR / "config.json")
    if config_template:
        report[".errorlimit/config.json"] = write_config(config_template, root / STATE_DIR / "config.json",
                                                         test_cmd, force, hidden_cmd, lint_cmd)
    config = load_config(root)
    for src in sorted(p for p in TEMPLATES_DIR.rglob("*") if p.is_file()):
        rel = src.relative_to(TEMPLATES_DIR).as_posix()
        dest_rel = destination(rel)
        dest = root / dest_rel
        text = read_text(src)
        if dest_rel == ".errorlimit/config.json":
            continue
        if dest_rel == ".claude/settings.json":
            report[dest_rel] = merge_settings(text, dest, force)
        elif dest_rel in (".gitignore", ".gitattributes"):
            report[dest_rel] = merge_gitignore(text, dest)
        elif dest.exists() and not force:
            report[dest_rel] = "kept"
        else:
            atomic_write(dest, text)
            report[dest_rel] = "written"
            if dest_rel.startswith("tests/") and not _append_jsonl(
                    root / STATE_DIR / "promotions.jsonl",
                    {"path": dest_rel, "sha256": sha256_file(dest), "at": now_iso(), "from": "errorlimit init"}):
                raise CliError(f"{STATE_DIR}/promotions.jsonl could not be written, so the Stop check would flag "
                               f"{dest_rel}; run `errorlimit init` again.")
    for sub in SUBDIRS:
        (root / STATE_DIR / sub).mkdir(parents=True, exist_ok=True)
    state_path = root / STATE_DIR / "state.json"
    if not state_path.exists():
        write_json(state_path, copy.deepcopy(DEFAULT_STATE))
        report[".errorlimit/state.json"] = "written"
    if first_init:
        from lib.approved_commands import start_record
        state = load_state(root)
        start_record(root, state)
        write_json(state_path, state)
        integrity.baseline(root)
    log_event(root, "init", report=report, force=force)
    changed = {k: v for k, v in report.items() if v not in ("kept", "unchanged")}
    lines = [f"errorlimit init in {root}: {len(changed)} file(s) written or merged, "
             f"{len(report) - len(changed)} kept"]
    lines += [f"  {v:9} {k}" for k, v in sorted(report.items())]
    if detection is not None:
        from lib.init_detect import render_detection
        from lib.shell import python3_status
        lines += render_detection(detection)
        ready, text = python3_status(root, config.get("test_command") or "")
        lines.append(f"Python: {'ready' if ready else 'not ready'}. {text}")
    from lib.review_clients import reviewer_sign_in_problem
    problem = reviewer_sign_in_problem(root)
    lines.append(f"Reviewers: not ready. {problem}" if problem else
                 "Reviewers: ready. Claude Code is signed in with your Claude subscription.")
    lines += ["Next steps:",
              "  1. Review .claude/settings.json (permission rules) and .errorlimit/config.json (test command).",
              "  2. Commit CLAUDE.md, .claude/, .errorlimit/config.json, features.json, PROGRESS.md, tests/.",
              "  3. Start Claude Code in this folder; the SessionStart card confirms the plugin is active.",
              "  4. Ask for changes; each stop runs the tests. /errorlimit:brief adds approved examples and hidden "
              "tests when you want them."]
    output(args, {"ok": True, "root": str(root), "report": report, "detection": detection}, "\n".join(lines))
    return 0


PROJECT_FILES = ("pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini", "package.json", "go.mod", "Cargo.toml")
TEST_FOLDERS = ("tests", "test", "spec")


def cmd_facts(args: Any) -> int:
    folder = Path(getattr(args, "project", None) or Path.cwd()).resolve()
    proc = git(folder, "rev-parse", "--show-toplevel")
    repo = proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None
    files = [name for name in PROJECT_FILES if (folder / name).is_file()]
    tests = [name for name in TEST_FOLDERS if (folder / name).is_dir()]
    tests += sorted(p.relative_to(folder).as_posix() for p in (folder / "src").glob("test*") if p.is_dir())
    initialized = is_initialized(folder)
    state = load_state(folder) if initialized else {}
    phase = state.get("phase") if initialized else None
    if phase is None:
        phase_text = "n/a (not initialized)"
    else:
        phase_text = f"{phase} (brief {state['brief_id']})" if phase != "idle" and state.get("brief_id") else str(phase)
    lines = [f"- Repository root: {repo or '(not a git repository)'}",
             f"- Project files present: {', '.join(files) or 'none'}",
             f"- Test folders: {', '.join(tests) or '(no test folder)'}",
             f"- Already initialized: {'yes (.errorlimit/config.json exists)' if initialized else 'no'}",
             f"- Phase: {phase_text}"]
    output(args, {"ok": True, "folder": str(folder), "repository_root": repo, "project_files": files, "test_folders": tests,
                  "initialized": initialized, "phase": phase}, "\n".join(lines))
    return 0
