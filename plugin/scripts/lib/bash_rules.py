from __future__ import annotations

import os
import posixpath
import re
import shlex
import tempfile
from pathlib import Path

from lib.bash_self import errorlimit_subcommand, reads_writer_folder  # noqa: F401  (public via this module)
from lib.bash_shell import drop_written_text, expand_assignments, mask_quotes, program_given

WRAPPERS = {"sudo", "doas", "env", "nohup", "time", "timeout", "nice", "ionice", "command", "builtin",
            "exec", "stdbuf", "xargs", "noglob"}
INTERPRETERS = {"bash", "sh", "zsh", "dash", "ksh", "fish", "source", ".", "python", "python3", "python2",
                "node", "perl", "ruby", "php", "pwsh", "powershell", "deno", "bun"}
READ_ONLY = {"ls", "cat", "head", "tail", "pwd", "echo", "printf", "grep", "rg", "find", "wc", "which", "stat",
             "du", "df", "env", "printenv", "date", "true", "type", "file", "tree", "less", "more", "test", "[",
             "diff", "sort", "uniq", "cut", "awk", "jq", "realpath", "dirname", "basename", "whoami", "id", "uname"}
READ_ONLY_GIT = {"status", "diff", "log", "show", "rev-parse", "ls-files", "blame", "describe", "shortlog"}
SHELLS = r"(?:ba|z|da|k|fi)?sh"

PROTECTED_FILES = {"BRIEF.md", "PLAN.approved.md", "features.json", "PROGRESS.md",
                   ".claude/settings.json", ".claude/settings.local.json"}
ERRORLIMIT_WRITABLE = (".errorlimit/tests_staging/", ".errorlimit/drafts/")
STATE_OVERRIDE_RE = re.compile(r"\berrorlimit(?:\.py)?\b[^|;&]*\bstate\s+set\s+(?:phase\s+(?:build|verify|"
                               r"accept)|brief_hash|brief_id|allowlist|plan_critiqued|last_review_commit)\b")
CONFIG_SET_RE = re.compile(r"\berrorlimit(?:\.py)?\b[^|;&]*\bconfig\s+set\b")
SECRET_RE = re.compile(r"(^|/)(\.env(\.[^/]*)?|\.netrc|\.npmrc|\.pypirc|credentials(\.json)?|"
                       r"id_(rsa|dsa|ecdsa|ed25519)[^/]*|[^/]+\.(pem|key|p12|pfx|jks|keystore))$", re.I)
HIDDEN_DIRS_RE = re.compile(r"(^|/)(\.git|\.obsidian|\.ssh|\.aws|\.gnupg)(/|$)")

WINDOWS = os.name == "nt"
DRIVE_RE = re.compile(r"^/(?:(?:proc/)?cygdrive/)?([A-Za-z])(?=/|$)")
TMP_RE = re.compile(r"^/tmp(?=/|$)")
TEMP_VAR_RE = re.compile(r"\$\{(?:TEMP|TMP)\}|\$(?:TEMP|TMP)(?!\w)")


def windows_path(raw: str) -> str:
    if not WINDOWS:
        return raw
    if not raw.startswith("/"):
        return raw
    p = posixpath.normpath(raw.replace("\\", "/"))
    m = DRIVE_RE.match(p)
    if m:
        return f"{m.group(1).upper()}:{p[m.end():] or '/'}"
    if TMP_RE.match(p):
        return Path(tempfile.gettempdir()).as_posix() + p[4:]
    return p


ARTIFACT_RE = re.compile(r"(^|/)(__pycache__|\.pytest_cache|\.hypothesis|\.mypy_cache|\.ruff_cache|node_modules)(/|$)|"
                         r"\.py[co]$")


def is_artifact(rel: str) -> bool:
    return bool(ARTIFACT_RE.search(rel.replace("\\", "/")))


def protected_reason(rel: str) -> str | None:
    if rel in PROTECTED_FILES:
        return f"{rel} is written only by the errorlimit CLI (rule: protected paths)."
    if rel == "tests" or rel.startswith("tests/") or "/tests/" in rel or rel.endswith("/tests"):
        return ("tests/ derives from the brief and the builder never edits it (rule: protected paths). "
                "If a test seems wrong, stop and say so; new tests go to .errorlimit/tests_staging/.")
    if rel == ".errorlimit" or rel.startswith(".errorlimit/"):
        if rel.startswith(ERRORLIMIT_WRITABLE):
            return None
        return ".errorlimit/ is state the agent may not author (rule: protected paths); use the errorlimit CLI."
    if HIDDEN_DIRS_RE.search(rel):
        return f"{rel} is inside a protected directory (rule: protected paths: .git, .obsidian, key stores)."
    if SECRET_RE.search(rel):
        return f"{rel} looks like a secret or key file (rule: protected paths); never read or edit it."
    return None


def protected_roots(config: dict) -> list[Path]:
    out: list[Path] = []
    for item in config.get("protected_roots") or []:
        try:
            out.append(Path(os.path.normpath(str(Path(windows_path(str(item))).expanduser()))))
        except (OSError, ValueError):
            continue
    return out



def split_segments(command: str) -> list[str]:
    text = re.sub(r"\d*>&\d+|&>>?|>&", " ", command)
    parts = re.split(r"\|\||&&|;|\||\r?\n|&(?=\s|$)", text)
    segments = [p.strip() for p in parts if p and p.strip()]
    extra: list[str] = []
    for seg in segments:
        m = re.search(r"\b(?:" + SHELLS + r"|eval)\s+(?:-\S+\s+)*(?:-c\s+)?(['\"])(.+?)\1", seg, re.S)
        if m and m.group(2).strip() and m.group(2) != seg:
            extra.extend(split_segments(m.group(2)))
        for a, b in re.findall(r"\$\(([^()]*)\)|`([^`]*)`", seg):
            inner = (a or b).strip()
            if inner:
                extra.extend(split_segments(inner))
    return segments + extra


def tokens(segment: str) -> list[str]:
    try:
        toks = shlex.split(segment, posix=True)
    except ValueError:
        toks = segment.split()
    while toks:
        head = toks[0]
        if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", head):
            toks = toks[1:]
            continue
        if head in WRAPPERS:
            toks = toks[1:]
            if head == "timeout" and toks and re.match(r"^\d", toks[0]):
                toks = toks[1:]
            if head in ("sudo", "doas") and len(toks) > 1 and toks[0] in ("-u", "-g"):
                toks = toks[2:]
            while toks and toks[0].startswith("-"):
                toks = toks[1:]
            continue
        break
    return toks


NESTED_MARK = "ERRORLIMIT_NESTED=1"


def runs_errorlimit_hook(segment: str) -> bool:
    toks = tokens(segment)
    for i, tok in enumerate(toks):
        if tok.endswith("errorlimit.py") or os.path.basename(tok) == "errorlimit":
            rest = toks[i + 1:]
            while rest and len(name := rest[0].split("=", 1)[0]) > 2 and name.startswith("--"):
                if "--project".startswith(name):
                    rest = rest[1 if "=" in rest[0] else 2:]
                elif "--json".startswith(name) or "--list-commands".startswith(name):
                    rest = rest[1:]
                else:
                    break
            return bool(rest) and rest[0] == "hook"
    return False


def unmarked_nested_claude(segment: str, command: str) -> bool:
    toks = tokens(segment)
    if NESTED_MARK in command or not toks or os.path.basename(toks[0]).lower().split(".")[0] != "claude":
        return False
    return any(t in ("-p", "--print") or t.startswith("--print=") for t in toks[1:])


def stashes_all(segment: str) -> bool:
    m = GIT_STASH.search(segment)
    try:
        args = shlex.split(m.group(1)) if m else []
    except ValueError:
        args = m.group(1).split()
    if args[:1] in (["push"], ["save"]):
        args = args[1:]
    elif args and not args[0].startswith("-"):
        return False
    while args and args[0] != "--":
        if args[0] in ("-m", "--message", "--pathspec-from-file"):
            args = args[1:]
        elif re.fullmatch(r"--al?l?|-[^-m]*a.*", args[0]):
            return True
        args = args[1:]
    return False


def is_read_only(command: str) -> bool:
    segments = split_segments(command)
    if not segments or redirect_targets(command):
        return False
    for seg in segments:
        toks = tokens(seg)
        if not toks:
            continue
        head = os.path.basename(toks[0])
        if head in READ_ONLY:
            continue
        if head == "git" and len(toks) > 1 and toks[1] in READ_ONLY_GIT:
            continue
        if (sub := errorlimit_subcommand(seg)) == "status" or (sub == "state" and "get" in toks):
            continue
        return False
    return True



GIT = r"\bgit\b(?:\s+(?:-c\s+\S+|-C\s+\S+|--git-dir=\S+|--work-tree=\S+|--no-pager|-[a-zA-Z]))*\s+"
GIT_CLEAN = re.compile(GIT + r"clean\b")
GIT_STASH = re.compile(GIT + r"stash\b(.*)", re.S)
GIT_RESET_HARD = re.compile(GIT + r"reset\b[^|;&]*--hard")
GIT_PUSH_FORCE = re.compile(GIT + r"push\b[^|;&]*(\s--force(-with-lease|-if-includes)?\b|\s-[a-zA-Z]*f[a-zA-Z]*\b|\s\+\S+)")
GIT_BRANCH_D = re.compile(GIT + r"branch\b[^|;&]*(\s-D\b|\s--delete\s+--force\b|\s-[a-zA-Z]*[dD][a-zA-Z]*f|"
                          r"\s-f[a-zA-Z]*[dD])[^|;&]*\b(main|master|trunk|develop)\b")
WINDOWS_DESTRUCTIVE = re.compile(r"(^|[\s;&|\"'])(rmdir|rd)\s+(/s|-s)\b|(^|[\s;&|\"'])del\s+/[a-z]*[sq]|"
                                 r"Remove-Item\b[^|;&]*-Recurse", re.I)
SQL_DROP = re.compile(r"\b(DROP\s+(TABLE|DATABASE|SCHEMA|INDEX|VIEW|USER|ROLE)\b|TRUNCATE\s+TABLE\b|TRUNCATE\s+\w+\s*;)",
                      re.I)
FIRST_TOKEN_DESTRUCTIVE = {"shutdown", "reboot", "halt", "poweroff", "mkfs"}
CHMOD_777 = re.compile(r"\bchmod\b(?=[^|;&]*\s-[a-zA-Z]*R)(?=[^|;&]*\s(0?777|a\+rwx|ugo\+rwx))")
CHOWN_ROOT = re.compile(r"\bchown\b[^|;&]*\s-[a-zA-Z]*R[^|;&]*\s(/|~|\$HOME)(\s|$)")
DOWNLOAD = re.compile(r"\b(curl|wget)\b")
PIPE_SH = re.compile(r"(?<!\|)\|(?!\|)\s*(sudo\s+(?:-\S+\s+)*)?(?:\S*/)?(?P<kind>" + SHELLS
                     + r"|python[\d.]*|perl|node|ruby)(?:\.exe)?\b(?P<args>[^|;&\n]*)")
PROC_SUB = re.compile(r"\b" + SHELLS + r"\s+<\(\s*(curl|wget)\b")
RMTREE = re.compile(r"rmtree\([^)]*(expanduser|HOME|['\"]/['\"])")
MISC_DESTRUCTIVE = [
    (re.compile(r"\bdd\b[^|;&]*\bof=/dev/(sd|nvme|hd|disk|mmcblk|vd|xvd)"), "dd onto a block device"),
    (re.compile(r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:"), "fork bomb"),
    (re.compile(r"\bkill\s+-9\s+-1\b"), "killing every process"),
    (re.compile(r"\bcrontab\s+-r\b"), "crontab -r wipes the crontab"),
    (re.compile(r">\s*/dev/(sd|nvme|hd|disk)"), "writing onto a block device"),
]
TEMP_ROOTS = {Path(tempfile.gettempdir())} | (set() if WINDOWS else {Path("/tmp"), Path("/var/tmp"), Path("/dev/shm")})
RM_NAMES = {"rm", "/bin/rm", "/usr/bin/rm", "unlink", "shred"}


def delete_without_where(text: str) -> bool:
    for m in re.finditer(r"\bDELETE\s+FROM\s+[\w.\"`\[\]]+(?P<rest>[^;]*)", text, re.I):
        if not re.search(r"\bWHERE\b", m.group("rest"), re.I):
            return True
    return False


def resolve_target(raw: str, cwd: Path) -> tuple[Path | None, bool, bool]:
    t = raw.strip("\"'")
    glob_all = t in ("*", "./*") or t.endswith("/*")
    base = t[:-2] if t.endswith("/*") else ("." if t in ("*", "./*") else t)
    base = (base or ".").replace("${HOME}", "~").replace("$HOME", "~")
    base = TEMP_VAR_RE.sub(lambda _: Path(tempfile.gettempdir()).as_posix(), base)
    if "$" in base or "`" in base:
        return None, True, glob_all
    p = Path(windows_path(base)).expanduser()
    if not p.is_absolute():
        p = cwd / p
    return Path(os.path.normpath(str(p))), False, glob_all


def target_reason(raw: str, recursive: bool, root: Path, cwd: Path, protected: list[Path]) -> str | None:
    resolved, variable, _ = resolve_target(raw, cwd)
    if variable:
        if recursive:
            return f"rm -r with a variable in the target ({raw}): an empty variable turns it into a root delete"
        return None
    assert resolved is not None
    root_r = Path(os.path.normpath(str(root)))
    if resolved == root_r or resolved in root_r.parents or any(resolved == b for b in protected):
        return f"delete aimed at {resolved} (a protected root or the project root)"
    if root_r in resolved.parents:
        rel = resolved.relative_to(root_r).as_posix()
        why = protected_reason(rel)
        return f"delete of {rel}: {why}" if why else None
    if recursive and not any(t in resolved.parents for t in TEMP_ROOTS):
        return f"recursive delete outside the project ({resolved})"
    return None


def rm_reason(args: list[str], root: Path, cwd: Path, protected: list[Path]) -> str | None:
    recursive = False
    targets: list[str] = []
    for a in args:
        if a == "--":
            continue
        if a.startswith("--"):
            if a in ("--recursive", "--no-preserve-root"):
                recursive = True
            continue
        if a.startswith("-") and len(a) > 1:
            if "r" in a or "R" in a:
                recursive = True
            continue
        targets.append(a)
    for t in targets:
        why = target_reason(t, recursive, root, cwd, protected)
        if why:
            return why
    return None


def find_reason(toks: list[str], segment: str, root: Path, cwd: Path, protected: list[Path]) -> str | None:
    if not toks or os.path.basename(toks[0]) != "find":
        return None
    if not re.search(r"(^|\s)-(delete|exec\s+(rm|unlink|shred))\b", segment):
        return None
    paths: list[str] = []
    for t in toks[1:]:
        if t.startswith("-") or t in ("!", "(", ")"):
            break
        paths.append(t)
    for p in paths or ["."]:
        why = target_reason(p, True, root, cwd, protected)
        if why:
            return f"find -delete/-exec rm: {why}"
    return None


def destructive_reason(command: str, root: Path, cwd: Path, protected: list[Path]) -> str | None:
    command = expand_assignments(drop_written_text(command))
    checks = [
        (WINDOWS_DESTRUCTIVE, "recursive delete (rmdir /s, del /s, Remove-Item -Recurse)"),
        (GIT_CLEAN, "`git clean` deletes untracked files; list them with `git status` and remove specific files by hand"),
        (GIT_RESET_HARD, "`git reset --hard` discards work; use `git stash` or `git checkout -- <file>`"),
        (GIT_PUSH_FORCE, "force push rewrites shared history"),
        (GIT_BRANCH_D, "deleting the main branch"),
        (SQL_DROP, "DROP/TRUNCATE destroys data"),
        (CHMOD_777, "chmod -R 777 opens every file to everyone"),
        (CHOWN_ROOT, "recursive chown of a root directory"),
        (PROC_SUB, "running a download through process substitution runs unreviewed code"),
        (RMTREE, "shutil.rmtree aimed at the home or root directory"),
    ] + MISC_DESTRUCTIVE
    for rx, why in checks:
        if rx.search(command):
            return why
    if (got := DOWNLOAD.search(masked := mask_quotes(command))) and any(not program_given("sh" if m["kind"].endswith("sh") else m["kind"].rstrip("0123456789."),
                                     command[m.start("args"):m.end("args")]) for m in PIPE_SH.finditer(masked, got.end())):
        return "piping a download into an interpreter runs unreviewed code"
    if delete_without_where(command):
        return "DELETE FROM without WHERE deletes every row"
    for seg in split_segments(command):
        if stashes_all(seg):
            return ("`git stash --all` also stashes errorlimit's own records (.errorlimit/), so its checks stop "
                    "working and `git stash pop` then fails; use `git stash` or `git stash -u`")
        toks = tokens(seg)
        if toks and os.path.basename(toks[0]).split(".")[0] in FIRST_TOKEN_DESTRUCTIVE:
            return f"`{os.path.basename(toks[0])}` shuts the machine down or formats a filesystem"
        for i, tok in enumerate(toks):
            if tok in RM_NAMES:
                why = rm_reason(toks[i + 1:], root, cwd, protected)
                if why:
                    return why
        why = find_reason(toks, seg, root, cwd, protected)
        if why:
            return why
    return None



REDIRECT_RE = re.compile(r"(?<![<>&\d])\d?>{1,2}\|?\s*(\"[^\"]+\"|'[^']+'|[^\s|;&<>()]+)")
DEST_CMDS = {"cp", "mv", "install", "ln", "rsync", "scp"}


def redirect_targets(command: str) -> list[str]:
    text = re.sub(r"\d*>&\d+|&>>?|>&", " ", command)
    out = []
    for m in REDIRECT_RE.finditer(text):
        t = m.group(1).strip("\"'")
        dev = posixpath.normpath(t.replace("\\", "/") if WINDOWS else t)
        if t and not dev.startswith("/dev/"):
            out.append(t)
    return out


def write_targets(command: str) -> list[str]:
    targets = redirect_targets(command)
    for seg in split_segments(command):
        toks = tokens(seg)
        if not toks:
            continue
        head, args = os.path.basename(toks[0]), toks[1:]
        plain = [a for a in args if not a.startswith("-")]
        if head == "tee":
            targets += plain
        elif head in DEST_CMDS and len(plain) >= 2:
            targets.append(plain[-1])
        elif head in {"touch", "truncate", "shred", "unlink"}:
            targets += plain
        elif head in {"sed", "perl"} and ("--in-place" in args or any(
                a.startswith("-") and not a.startswith("--") and "i" in a[1:] for a in args)):
            targets += plain[1:] if head == "sed" else plain
        elif head == "git" and len(toks) > 2 and toks[1] in ("rm", "mv"):
            targets += [a for a in toks[2:] if not a.startswith("-")]
        elif head in ("curl", "wget"):
            for i, a in enumerate(args):
                if a in ("-o", "--output", "-O") and i + 1 < len(args):
                    targets.append(args[i + 1])
        elif head == "dd":
            targets += [a[3:] for a in args if a.startswith("of=")]
    return [t for t in targets if t]



PKG_RULES = [
    ("pypi", re.compile(r"^(?:python[23]?\s+-m\s+)?(?:pip[23]?|pipx)\s+install\b|^uv\s+pip\s+install\b|"
                        r"^uv\s+(?:add|tool\s+install)\b|^poetry\s+add\b|^pipenv\s+install\b")),
    ("npm", re.compile(r"^(?:npm|pnpm|yarn|bun)\s+(?:install|i|add)\b")),
    ("crates", re.compile(r"^cargo\s+(?:add|install)\b")),
    ("go", re.compile(r"^go\s+(?:get|install)\b")),
    ("rubygems", re.compile(r"^gem\s+install\b|^bundle\s+add\b")),
]
VALUE_FLAGS = {"-r", "--requirement", "-c", "--constraint", "-i", "--index-url", "--extra-index-url", "-t",
               "--target", "-f", "--find-links", "--python", "-p", "--features", "-F", "--registry", "--git",
               "--path", "--branch", "--tag", "--rev", "--prefix", "--root", "-w", "--workspace", "--filter",
               "--version", "--source", "--group", "-G", "-e", "--editable", "--config-settings", "-C"}
SKIP_PREFIX = ("./", "../", "/", "~", "file:", "git+", "http://", "https://", "ssh://", "github:", "npm:",
               "workspace:", "link:")
SKIP_SUFFIX = (".txt", ".whl", ".tar.gz", ".zip", ".gem", ".tgz", ".toml", ".lock")


def normalize_name(eco: str, token: str) -> str:
    t = token.strip("\"'")
    if eco == "npm":
        if t.startswith("@"):
            idx = t.find("@", 1)
            return t[:idx] if idx > 0 else t
        return t.split("@", 1)[0]
    if eco == "pypi":
        return re.split(r"[\[<>=!~;@ ]", t, maxsplit=1)[0].lower()
    if eco in ("crates", "go"):
        return t.split("@", 1)[0]
    return t.split(":", 1)[0]


def package_requests(command: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for seg in split_segments(command):
        toks = tokens(seg)
        if not toks:
            continue
        text = " ".join(toks)
        for eco, rx in PKG_RULES:
            m = rx.match(text)
            if not m:
                continue
            args = toks[len(m.group(0).split()):]
            skip_next = False
            for a in args:
                if skip_next:
                    skip_next = False
                    continue
                if a in VALUE_FLAGS:
                    skip_next = True
                    continue
                if a.startswith("-") or a in (".", "..") or a.startswith(SKIP_PREFIX) or a.endswith(SKIP_SUFFIX):
                    continue
                name = normalize_name(eco, a)
                if name:
                    out.append((eco, name))
            break
    return out
