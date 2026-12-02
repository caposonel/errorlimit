from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path

from lib.integrity import owner_claude

BILLING_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX",
                "CLAUDE_CODE_USE_FOUNDRY")
SUBSCRIPTION = ("claude.ai", "oauth_token")
PER_USE = {"api_key": "a pay-per-use Anthropic account (an API key)",
           "api_key_helper": "a pay-per-use Anthropic account through an API key helper (apiKeyHelper in Claude Code's "
                             "settings)",
           "third_party": "a pay-per-use cloud provider (Bedrock, Vertex or Foundry)"}


def strip_billing_env(env: dict) -> dict:
    return {k: v for k, v in env.items() if k.upper() not in BILLING_VARS}


def billing_problem(exe: str, env: dict, cwd: Path | None = None) -> str | None:
    login = (f"Run `{sign_in_command(exe)}` once in a terminal and sign in with the account that has your Claude "
             "plan (not an Anthropic Console account), then try again.")
    try:
        cp = subprocess.run([exe, "auth", "status", "--json"], cwd=str(cwd) if cwd else None, env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (f"errorlimit could not ask Claude Code which account it is signed in with ({type(exc).__name__}), "
                f"so the Claude reviewers did not run. {login}")
    try:
        status = json.loads(cp.stdout)
    except ValueError:
        status = None
    method = status.get("authMethod") if isinstance(status, dict) else None
    if cp.returncode == 0 and method in SUBSCRIPTION:
        return None
    if method in PER_USE:
        return (f"Claude Code on this computer is signed in to {PER_USE[method]}, not your Claude plan, so the "
                f"Claude reviewers did not run and nothing was billed. {login}")
    if method == "none":
        return f"Claude Code is not signed in, so the Claude reviewers did not run. {login}"
    return (f"errorlimit could not read which account Claude Code is signed in with (`auth status` exited "
            f"{cp.returncode}), so the Claude reviewers did not run. {login}")


def _ps_quote(text: str) -> str:
    return text if re.fullmatch(r"[\w.-]+", text) else "'" + text.replace("'", "''") + "'"


def sign_in_command(exe: str) -> str:
    if os.name != "nt":
        return f"{shlex.quote(exe)} auth login"
    word = _ps_quote(exe)
    return f"{'& ' if word.startswith(chr(39)) else ''}{word} auth login"


def second_terminal_command(agent: str, prompt_path: Path, out_path: Path, root: Path, max_turns: int = 40) -> str:
    q = _ps_quote if (nt := os.name == "nt") else shlex.quote
    run = owner_claude(f"-p --agent {q(agent)} --output-format json --max-turns {int(max_turns)} "
                       f"--no-session-persistence > {q(str(out_path))}",
                       f"{'Get-Content -Raw' if nt else 'cat'} {q(str(prompt_path))} | ")
    return f"Set-Location -ErrorAction Stop {q(str(root))}; {run}" if nt else f"cd {q(str(root))} && {run}"
