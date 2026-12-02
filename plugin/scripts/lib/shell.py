from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

WINDOWS = os.name == "nt"
SCREEN = json.dumps([sys.executable, "-X", "utf8", str(Path(__file__).resolve().parents[1] / "errorlimit.py"), "screen"])
SHELL_NAMES = ("bash.exe", "sh.exe", "bash", "sh")
NO_GIT_BASH = ("Git Bash not found, so the command did not run. Install Git for Windows "
               "(https://git-scm.com/downloads/win), or set CLAUDE_CODE_GIT_BASH_PATH to its bash.exe.")


def git_bash() -> str:
    named = os.environ.get("CLAUDE_CODE_GIT_BASH_PATH", "")
    if named and Path(named).name.lower() in SHELL_NAMES and Path(named).is_file():
        return named
    git = shutil.which("git")
    places = [p / "bin" / "bash.exe" for p in list(Path(git).parents)[:3]] if git else []
    places += [Path(os.environ[var], *sub) / "bin" / "bash.exe"
               for var, sub in (("ProgramFiles", ["Git"]), ("LOCALAPPDATA", ["Programs", "Git"])) if os.environ.get(var)]
    for place in places:
        if place.is_file():
            return str(place)
    raise OSError(NO_GIT_BASH)


def has_console() -> bool:
    if not WINDOWS:
        return False
    import ctypes
    return bool(ctypes.WinDLL("kernel32").GetConsoleCP())


def shell_argv(command: str) -> list[str]:
    return [git_bash(), "-c", command] if WINDOWS else ["/bin/sh", "-c", command]


def _text(data) -> str:
    return data.decode("utf-8", "replace") if isinstance(data, bytes) else (data or "")


def run_command(cmd, cwd: Path, timeout_s: float, env: dict | None = None) -> dict:
    t0 = time.monotonic()
    env = {"PYTHONIOENCODING": "utf-8", "ERRORLIMIT_SCREEN": SCREEN, **(os.environ if env is None else env)}
    try:
        argv = shell_argv(cmd) if isinstance(cmd, str) else cmd
        proc = subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True, encoding="utf-8", errors="replace",
                              timeout=timeout_s, env=env, stdin=subprocess.DEVNULL)
        return {"exit_code": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr, "timed_out": False,
                "elapsed_s": round(time.monotonic() - t0, 2)}
    except subprocess.TimeoutExpired as exc:
        return {"exit_code": None, "stdout": _text(exc.stdout), "stderr": f"timed out after {timeout_s}s",
                "timed_out": True, "elapsed_s": round(time.monotonic() - t0, 2)}
    except OSError as exc:
        return {"exit_code": 127, "stdout": "", "stderr": str(exc), "timed_out": False, "elapsed_s": 0.0,
                "not_run": True}


def _first_line(text: str) -> str:
    return next((line.strip()[:200] for line in text.splitlines() if line.strip()), "")


def python3_status(root: Path, test_command: str = "") -> tuple[bool, str]:
    res = run_command("python3 -c 'import sys; print(\"%d.%d\" % sys.version_info[:2])'", root, 60)
    version = _first_line(res["stdout"])
    if res["exit_code"] != 0 or not re.fullmatch(r"\d+\.\d+", version):
        why = _first_line(res["stderr"] + "\n" + res["stdout"]) or f"exit {res['exit_code']}"
        return False, (f"`python3` does not run here ({why}). errorlimit's hooks and test commands call `python3`: "
                       "install Python 3.10 or newer so that `python3 --version` works in Git Bash or a terminal.")
    if tuple(int(n) for n in version.split(".")) < (3, 10):
        return False, f"`python3` is Python {version}; errorlimit needs 3.10 or newer."
    if "pytest" not in test_command:
        return True, f"`python3` is Python {version}."
    if run_command("python3 -m pytest --version", root, 60)["exit_code"] != 0:
        return False, (f"`python3` is Python {version} but has no pytest, which the test command uses. "
                       "Install it with `python3 -m pip install pytest`.")
    return True, f"`python3` is Python {version}, with pytest."
