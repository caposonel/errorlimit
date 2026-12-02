from __future__ import annotations

import time
from pathlib import Path

from lib.review_clients import normalize_findings, render_prompt, run_headless_agent

CLAUDE_CRITICS = {
    "failing_input": ("critic_failing_input", "blind"),
    "test_adequacy": ("critic_test_adequacy", "tests"),
}
ADVISORY = ("test_adequacy",)
LEGACY = ("claude",)
ALL_CRITICS = tuple(CLAUDE_CRITICS) + LEGACY


def critic_entry(cfg: dict, name: str) -> dict:
    return dict(((cfg.get("review") or {}).get(name)) or {})


def critic_variant(name: str) -> str:
    return CLAUDE_CRITICS[name][1] if name in CLAUDE_CRITICS else "full"


def default_critics(cfg: dict, state: dict) -> list[str]:
    out = []
    for name in ALL_CRITICS:
        entry = critic_entry(cfg, name)
        if not entry.get("enabled"):
            continue
        if entry.get("only_size") and state.get("size") not in entry["only_size"]:
            continue
        out.append(name)
    return out


def run_critic(name: str, root: Path, cfg: dict, packet_path: Path, packet_text: str) -> dict:
    if name in CLAUDE_CRITICS:
        return run_claude_critic(name, Path(root), cfg, Path(packet_path))
    return {"reviewer": name, "family": name, "ok": False, "error": f"unknown critic {name!r}", "findings": []}


def run_claude_critic(name: str, root: Path, cfg: dict, packet_path: Path) -> dict:
    prompt_name = CLAUDE_CRITICS[name][0]
    entry = critic_entry(cfg, name)
    model = str(entry.get("model") or "haiku")
    prompt = render_prompt(prompt_name, PACKET_SECTION=f"Packet file: {packet_path}\nRead it with your Read tool before anything else.")
    t0 = time.time()
    res = run_headless_agent("critic", prompt, root, int(entry.get("timeout_s") or 900),
                             max_turns=int(entry.get("max_turns") or 40), model_override=model)
    out = {"reviewer": name, "family": "anthropic", "ok": False, "unavailable": False, "error": res.get("error"),
           "findings": [], "raw": res.get("text") or "", "elapsed_s": round(time.time() - t0, 1), "model": model,
           "nested_supported": res.get("nested_supported", True), "meta": res.get("meta") or {},
           "command": res.get("command"), "prompt": prompt}
    if not res["ok"]:
        return out
    if res.get("json") is None:
        out["error"] = f"{name} critic returned no parseable JSON findings"
        return out
    out["findings"] = normalize_findings(res["json"], name, "anthropic")
    out["ok"] = True
    return out

