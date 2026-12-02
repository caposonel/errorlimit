from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

from lib.claude_runs import billing_problem, second_terminal_command, strip_billing_env  # noqa: F401 (re-exported)
from lib.integrity import NESTED_ENV

NESTING_VARS = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_PID",
                "CLAUDE_CODE_SESSION_ID")
NESTING_MARKERS = ("nested", "nesting", "already running", "claudecode", "from within claude",
                   "inside claude code", "inside a claude code", "recursive session")
PROMPT_DIR = Path(__file__).resolve().parent / "prompts"
SEVERITIES = {"high": "high", "critical": "high", "blocker": "high", "medium": "medium", "moderate": "medium",
              "low": "low", "minor": "low", "info": "low", "nit": "low"}
MAX_FINDINGS_PER_REVIEWER = 50
NO_CLAUDE = "claude executable not found on PATH (install Claude Code or set ERRORLIMIT_CLAUDE_BIN)"


def load_prompt(name: str) -> str:
    return (PROMPT_DIR / f"{name}.md").read_text(encoding="utf-8-sig")


def render_prompt(name: str, **fields: Any) -> str:
    text = load_prompt(name)
    if "{{FINDINGS_SCHEMA}}" in text:
        fields.setdefault("FINDINGS_SCHEMA", load_prompt("findings_schema").strip())
    for key, value in fields.items():
        text = text.replace("{{" + key + "}}", str(value))
    return text


def claude_binary() -> str | None:
    return os.environ.get("ERRORLIMIT_CLAUDE_BIN") or shutil.which("claude")


def reviewer_sign_in_problem(root: Path) -> str | None:
    exe = claude_binary()
    return billing_problem(exe, _env_for("inherited"), root) if exe else NO_CLAUDE


def plugin_root() -> Path:
    env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    return Path(env) if env else Path(__file__).resolve().parents[2]


def parse_frontmatter(text: str) -> tuple[dict, str]:
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}, text
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return {}, text
    meta: dict[str, Any] = {}
    key = None
    for line in lines[1:end]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if key and re.match(r"^\s+-\s+", line):
            meta.setdefault(key, [])
            if isinstance(meta[key], list):
                meta[key].append(line.split("-", 1)[1].strip().strip("'\""))
            continue
        m = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            meta[key] = [] if val == "" else val.strip("'\"")
    return meta, "\n".join(lines[end + 1:])


def _as_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return [str(v).strip() for v in value if str(v).strip()]
    return [v.strip() for v in str(value).strip("[]").split(",") if v.strip()]


def agent_definition(agent: str, model_override: str | None = None) -> dict | None:
    path = plugin_root() / "agents" / f"{agent}.md"
    if not path.is_file():
        return None
    meta, body = parse_frontmatter(path.read_text(encoding="utf-8-sig", errors="replace"))
    definition: dict[str, Any] = {"description": str(meta.get("description") or f"errorlimit {agent} agent"),
                                  "prompt": body.strip()}
    for key in ("tools", "disallowedTools"):
        values = _as_list(meta.get(key))
        if values:
            definition[key] = values
    model = model_override or meta.get("model")
    if model:
        definition["model"] = str(model)
    if str(meta.get("maxTurns", "")).isdigit():
        definition["maxTurns"] = int(meta["maxTurns"])
    if meta.get("effort"):
        definition["effort"] = str(meta["effort"])
    if str(meta.get("omitClaudeMd", "")).lower() in ("true", "yes", "1", "on"):
        definition["omitClaudeMd"] = True
    return definition


def write_agents_file(agent: str, definition: dict) -> Path:
    fd, name = tempfile.mkstemp(prefix="errorlimit-agents-", suffix=".json")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({agent: definition}, fh)
    return Path(name)


def build_headless_command(exe: str, agent: str, max_turns: int, agents_file: Path | None) -> list[str]:
    cmd = [exe, "-p", "--agent", agent, "--output-format", "json", "--max-turns", str(int(max_turns)),
           "--no-session-persistence"]
    if agents_file:
        cmd += ["--agents", str(agents_file)]
    return cmd


def _display_command(cmd: list[str]) -> str:
    return shlex.join(cmd) + " < <prompt>"


def _env_for(variant: str) -> dict:
    env = strip_billing_env(dict(os.environ))
    env[NESTED_ENV] = "1"
    if variant == "cleared":
        for var in NESTING_VARS:
            env.pop(var, None)
    return env


def _parse_result_json(stdout: str) -> dict | None:
    stdout = (stdout or "").strip()
    if not stdout:
        return None
    try:
        data = json.loads(stdout)
        return data if isinstance(data, dict) else None
    except ValueError:
        pass
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                if isinstance(data, dict) and data.get("type") == "result":
                    return data
            except ValueError:
                continue
    return None


def _looks_like_nesting_error(err: str) -> bool:
    low = (err or "").lower()
    return any(marker in low for marker in NESTING_MARKERS)


def _looks_like_agents_error(err: str) -> bool:
    low = (err or "").lower()
    return "--agents" in low or "agents configuration" in low


def _run_once(cmd: list[str], prompt: str, root: Path, env: dict, timeout_s: int) -> dict:
    shown = _display_command(cmd)
    try:
        cp = subprocess.run(cmd, cwd=str(root), env=env, input=prompt, capture_output=True,
                            text=True, encoding="utf-8", errors="replace", timeout=timeout_s)
    except subprocess.TimeoutExpired:
        return {"ok": False, "text": "", "json": None, "error": f"claude -p timed out after {timeout_s}s",
                "timed_out": True, "command": shown, "meta": {}}
    except OSError as exc:
        return {"ok": False, "text": "", "json": None, "error": f"could not start claude: {exc}", "command": shown, "meta": {}}
    parsed = _parse_result_json(cp.stdout)
    if parsed is None:
        err = (cp.stderr.strip() or cp.stdout.strip() or f"claude exited {cp.returncode} with no output")[:2000]
        return {"ok": False, "text": cp.stdout, "json": None, "error": err, "command": shown, "meta": {}}
    result = parsed.get("result")
    text = result if isinstance(result, str) else ("" if result is None else json.dumps(result))
    meta = {k: parsed.get(k) for k in ("session_id", "num_turns", "total_cost_usd", "duration_ms", "subtype", "is_error")}
    failed = bool(parsed.get("is_error")) or parsed.get("subtype") not in (None, "success") or cp.returncode != 0
    if not failed:
        return {"ok": True, "text": text, "json": extract_json(text), "error": None, "command": shown, "meta": meta}
    err = (text.strip() or cp.stderr.strip() or f"claude exited {cp.returncode} ({parsed.get('subtype')})")[:2000]
    return {"ok": False, "text": text, "json": extract_json(text), "error": err, "command": shown, "meta": meta}


def run_headless_agent(agent: str, prompt: str, root: Path, timeout_s: int = 900, max_turns: int = 40,
                       model_override: str | None = None) -> dict:
    result = _run_headless_agent(agent, prompt, root, timeout_s, max_turns, model_override)
    result["summary"] = result.get("error") or "ok"
    return result


def _run_headless_agent(agent: str, prompt: str, root: Path, timeout_s: int, max_turns: int,
                        model_override: str | None) -> dict:
    base = {"ok": False, "text": "", "json": None, "error": None, "nested_supported": True, "agent": agent,
            "command": None, "meta": {}, "variant": None}
    exe = claude_binary()
    if exe is None:
        return {**base, "error": NO_CLAUDE, "nested_supported": False}
    clear_nesting_vars = os.environ.get("ERRORLIMIT_CLEAR_NESTING_VARS", "") == "1"
    variants = ["cleared", "inherited"] if clear_nesting_vars else ["inherited", "cleared"]
    problem = billing_problem(exe, _env_for(variants[0]), Path(root))
    if problem:
        return {**base, "error": problem, "sign_in_refused": True}
    definition = agent_definition(agent, model_override)
    agents_file = write_agents_file(agent, definition) if definition else None
    use_agents = agents_file is not None
    errors: list[str] = []
    variant_index = 0
    try:
        for _attempt in range(3):
            variant = variants[variant_index]
            cmd = build_headless_command(exe, agent, max_turns, agents_file if use_agents else None)
            res = _run_once(cmd, prompt, Path(root), _env_for(variant), timeout_s)
            res["variant"] = variant
            if res["ok"]:
                return {**base, **res, "nested_supported": True}
            errors.append(f"[{variant}{'+agents' if use_agents else ''}] {res.get('error')}")
            if res.get("timed_out"):
                return {**base, **res, "error": "; ".join(errors)}
            if use_agents and _looks_like_agents_error(res.get("error") or ""):
                use_agents = False
                continue
            if _looks_like_nesting_error(res.get("error") or "") and variant_index == 0:
                variant_index = 1
                continue
            return {**base, **res, "error": "; ".join(errors),
                    "nested_supported": not _looks_like_nesting_error(res.get("error") or "")}
        return {**base, "error": "; ".join(errors), "nested_supported": False}
    finally:
        if agents_file:
            try:
                agents_file.unlink()
            except OSError:
                pass


def extract_json(text: str | None) -> Any:
    if not text:
        return None
    candidates = [m.group(1).strip() for m in re.finditer(r"```(?:json|JSON)?\s*(.*?)```", text, re.S)]
    candidates.append(text.strip())
    for cand in candidates:
        try:
            return json.loads(cand)
        except ValueError:
            continue
    decoder = json.JSONDecoder()
    for i, ch in enumerate(text):
        if ch in "[{":
            try:
                obj, _end = decoder.raw_decode(text[i:])
                return obj
            except ValueError:
                continue
    return None


def _clean_reproduction(value: Any) -> dict | None:
    if isinstance(value, str) and value.strip():
        return {"type": "input", "content": value.strip()}
    if not isinstance(value, dict):
        return None
    kind = str(value.get("type") or "").strip().lower()
    content = value.get("content") or value.get("command") or value.get("test") or value.get("input")
    if kind not in ("test", "command", "input") or not isinstance(content, str) or not content.strip():
        return None
    out = {"type": kind, "content": content.strip()}
    if isinstance(value.get("path"), str) and value["path"].strip():
        out["path"] = value["path"].strip()
    return out


def normalize_findings(data: Any, reviewer: str, family: str) -> list[dict]:
    items = data.get("findings") if isinstance(data, dict) else data
    if not isinstance(items, list):
        return []
    findings = []
    for n, item in enumerate(items, 1):
        if not isinstance(item, dict):
            continue
        claim = str(item.get("claim") or item.get("title") or item.get("description") or item.get("message") or "").strip()
        if not claim:
            continue
        location = str(item.get("location") or item.get("file") or item.get("path") or "").strip()
        if item.get("line") is not None and ":" not in location and location:
            location = f"{location}:{item['line']}"
        try:
            confidence = max(0.0, min(1.0, float(item.get("confidence", 0.5))))
        except (TypeError, ValueError):
            confidence = 0.5
        raw_id = str(item.get("id") or f"F{n}").strip()
        findings.append({"id": f"{reviewer}:{raw_id}", "severity": SEVERITIES.get(str(item.get("severity", "")).lower(), "medium"),
                         "claim": claim, "location": location, "reproduction": _clean_reproduction(item.get("reproduction")),
                         "confidence": confidence, "reviewer": reviewer, "family": family, "reproduced": None})
        if len(findings) >= MAX_FINDINGS_PER_REVIEWER:
            break
    return findings


def run_claude_reviewer(root: Path, cfg: dict, packet_path: Path, timeout_s: int | None = None,
                        prompt_name: str = "reviewer_code") -> dict:
    claude_cfg = (cfg.get("review") or {}).get("claude") or {}
    model = str(claude_cfg.get("model") or "haiku")
    max_turns = int(claude_cfg.get("max_turns") or 40)
    timeout_s = int(timeout_s or claude_cfg.get("timeout_s") or 900)
    prompt = render_prompt(prompt_name, PACKET_SECTION=f"Packet file: {packet_path}\nRead it with your Read tool before anything else.")
    t0 = time.time()
    res = run_headless_agent("reviewer", prompt, Path(root), timeout_s, max_turns=max_turns, model_override=model)
    out = {"reviewer": "claude", "family": "anthropic", "ok": False, "unavailable": False, "error": res.get("error"),
           "findings": [], "raw": res.get("text") or "", "elapsed_s": round(time.time() - t0, 1), "model": model,
           "nested_supported": res.get("nested_supported", True), "meta": res.get("meta") or {}, "command": res.get("command"),
           "prompt": prompt}
    if not res["ok"]:
        return out
    if res.get("json") is None:
        out["error"] = "claude reviewer returned no parseable JSON findings"
        return out
    out["findings"] = normalize_findings(res["json"], "claude", "anthropic")
    out["ok"] = True
    return out
