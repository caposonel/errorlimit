from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from lib.core import (CliError, append_ledger, atomic_write, is_initialized, load_state, log_event, main_folder, output,
                      read_json, read_text, resolve_root)
from lib.hooks_prompt import phase_rules

BUDGET = 10
MAX_LINES = 200
SAME_WORDS = 0.6
ITEM_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.*)$")
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
FRONT_RE = re.compile(r"\A---\n(.*?)\n---\n", re.S)
DENY_RE = re.compile(r"^\w+\((.*)\)$")
WORD_RE = re.compile(r"\w{4,}")
PROJECT_HEADING = "## Owner's rules for this project"


def _body(text: str) -> tuple[str, bool]:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    front = FRONT_RE.match(text)
    scoped = bool(front and re.search(r"(?m)^paths\s*:", front.group(1)))
    return COMMENT_RE.sub("", text[front.end():] if front else text), scoped


def rule_items(text: str) -> list[str]:
    items: list[str] = []
    current: list[str] | None = None
    fenced = False
    for line in _body(text)[0].split("\n"):
        bullet = ITEM_RE.match(line)
        if line.lstrip().startswith("```"):
            fenced = not fenced
        if fenced or not line.strip() or line.lstrip().startswith(("#", "```")):
            start = None
        elif bullet:
            start = bullet.group(1)
        elif current is None and line.startswith("**"):
            start = line
        else:
            if current is not None:
                current.append(line.strip())
            continue
        if current is not None:
            items.append(" ".join(current))
        current = [start.strip()] if start is not None else None
    if current is not None:
        items.append(" ".join(current))
    return items


def sources(home: Path, root: Path | None) -> list[dict]:
    found: list[tuple[str, Path]] = [("~/.claude/CLAUDE.md", home / "CLAUDE.md")]
    found += [(f"~/.claude/rules/{p.relative_to(home / 'rules').as_posix()}", p) for p in sorted((home / "rules").rglob("*.md"))]
    if root is not None:
        found += [("CLAUDE.md", root / "CLAUDE.md"), ("CLAUDE.local.md", root / "CLAUDE.local.md")]
        main = main_folder(root)
        if main != root:
            found += [(f"main folder {name}", main / name) for name in ("CLAUDE.md", "CLAUDE.local.md")]
        dot = root / ".claude"
        if dot.resolve() != home.resolve():
            found.append((".claude/CLAUDE.md", dot / "CLAUDE.md"))
            found += [(f".claude/rules/{p.relative_to(dot / 'rules').as_posix()}", p) for p in sorted((dot / "rules").rglob("*.md"))]
    out = []
    for label, path in found:
        if not path.is_file():
            continue
        text = read_text(path)
        body, scoped = _body(text)
        out.append({"label": label, "path": str(path), "scope": "on demand" if scoped else "always",
                    "items": rule_items(text), "chars": len(body.strip()), "lines": len(text.splitlines())})
    if root is not None and is_initialized(root):
        card = phase_rules(load_state(root).get("phase"))
        out.append({"label": "errorlimit session card", "path": None, "scope": "always", "items": card,
                    "chars": sum(len(r) for r in card), "lines": len(card)})
    return out


def deny_rules(home: Path, root: Path | None) -> list[tuple[str, str]]:
    files = [home / "settings.json"] + ([root / ".claude" / "settings.json", root / ".claude" / "settings.local.json"] if root else [])
    out: list[tuple[str, str]] = []
    for path in files:
        data = read_json(path, {})
        perms = data.get("permissions") if isinstance(data, dict) else None
        for rule in (perms.get("deny") if isinstance(perms, dict) else None) or []:
            match = DENY_RE.match(str(rule))
            needle = match.group(1).strip("*").strip().removeprefix("./").lower() if match else ""
            if len(needle) >= 4 and (str(rule), needle) not in out:
                out.append((str(rule), needle))
    return out


def _same(a: str, b: str) -> bool:
    if " ".join(a.lower().split()) == " ".join(b.lower().split()):
        return True
    wa, wb = set(WORD_RE.findall(a.lower())), set(WORD_RE.findall(b.lower()))
    return len(wa) >= 5 and len(wb) >= 5 and len(wa & wb) / len(wa | wb) >= SAME_WORDS


def audit(home: Path, root: Path | None) -> dict:
    srcs = sources(Path(home), Path(root) if root else None)
    flat = [(s["label"], item) for s in srcs for item in s["items"]]
    duplicates = [{"a": la, "b": lb, "text": ta} for i, (la, ta) in enumerate(flat) for lb, tb in flat[i + 1:] if _same(ta, tb)]
    checks = deny_rules(Path(home), Path(root) if root else None)
    enforced = []
    for label, item in flat:
        hit = next((rule for rule, needle in checks if needle in item.lower()), None)
        if hit:
            enforced.append({"source": label, "text": item, "check": hit})
    long_files = [s["label"] for s in srcs if s["lines"] > MAX_LINES]
    candidates = ([{"action": "merge", "where": f"{d['a']} and {d['b']}", "text": d["text"], "why": "the same rule is in both"}
                   for d in duplicates]
                  + [{"action": "cut", "where": e["source"], "text": e["text"], "why": f"the deny rule {e['check']} already blocks what it names"}
                     for e in enforced]
                  + [{"action": "split", "where": label, "text": "", "why": f"over {MAX_LINES} lines"} for label in long_files])
    for n, cand in enumerate(candidates, 1):
        cand["n"] = n
    always = sum(len(s["items"]) for s in srcs if s["scope"] == "always")
    return {"sources": [{**s, "items": len(s["items"])} for s in srcs], "always_loaded": always,
            "on_demand": sum(len(s["items"]) for s in srcs if s["scope"] != "always"), "budget": BUDGET,
            "over_budget": always > BUDGET, "duplicates": duplicates, "enforced": enforced, "long_files": long_files,
            "candidates": candidates, "home": str(home), "root": str(root) if root else None}


def render(res: dict) -> str:
    if not res["sources"]:
        return f"no rule files found under {res['home']}" + (f" or {res['root']}" if res["root"] else "")
    lines = [f"{res['always_loaded']} always-loaded rule items in a session here (budget {res['budget']}); "
             f"{res['on_demand']} more load on demand."]
    if res["over_budget"]:
        lines.append(f"That is over budget by {res['always_loaded'] - res['budget']}: past about ten, rules start to be skipped.")
    lines.append("items  chars  loads      file")
    lines += [f"{s['items']:5}  {s['chars']:5}  {s['scope']:9}  {s['label']}" for s in res["sources"]]
    if res["candidates"]:
        lines.append("Candidates (nothing changes until the owner approves by number):")
        for c in res["candidates"]:
            quoted = f': "{c["text"][:120]}"' if c["text"] else ""
            lines.append(f"{c['n']}. {c['action']}: {c['where']}{quoted} ({c['why']})")
    else:
        lines.append("No duplicate, already-enforced or over-long item found.")
    return "\n".join(lines)


def add_rule(path: Path, rule: str, heading: str | None, title: str) -> bool:
    raw = path.read_bytes() if path.is_file() else b""
    text = raw.decode("utf-8-sig", "replace").replace("\r\n", "\n")
    if " ".join(rule.lower().split()) in " ".join(text.lower().split()):
        return False
    bullet = f"- {rule}"
    lines = (text.rstrip("\n") or title).split("\n")
    if heading and heading in lines:
        end = next((i for i in range(lines.index(heading) + 1, len(lines)) if lines[i].startswith("#")), len(lines))
        while not lines[end - 1].strip():
            end -= 1
        lines.insert(end, bullet)
    else:
        lines += ["", heading, "", bullet] if heading else [bullet]
    out = "\n".join(lines) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    bom = "﻿" if raw.startswith(b"\xef\xbb\xbf") else ""
    atomic_write(path, bom + (out.replace("\n", "\r\n") if b"\r\n" in raw else out))
    return True


def _cmd_add(args: Any, home: Path, root: Path) -> int:
    rule = " ".join(str(getattr(args, "text", None) or "").split())
    if not rule:
        raise CliError("give the rule in the fewest words: errorlimit rules add \"<the rule>\" [--everywhere]")
    everywhere = bool(getattr(args, "everywhere", False))
    main = main_folder(root)
    path = home / "rules" / "owner.md" if everywhere else main / "CLAUDE.md"
    added = add_rule(path, rule, None if everywhere else PROJECT_HEADING, "# The owner" if everywhere else "# Project rules")
    if added and is_initialized(root):
        log_event(root, "rule_add", everywhere=everywhere, path=str(path), chars=len(rule))
        append_ledger(root, load_state(root).get("phase"), f'rule added to {path.name}: "{rule}"')
    where = "" if everywhere or main == root else " (the main folder: this session works in a copy of it)"
    output(args, {"ok": True, "added": added, "path": str(path), "rule": rule},
           f'added to {path}{where}: "{rule}"' if added else f"already in {path}{where}; nothing added")
    return 0


def cmd_rules(args: Any) -> int:
    home = Path(getattr(args, "claude_home", None) or Path.home() / ".claude").expanduser()
    root = resolve_root(args)
    if getattr(args, "action", None) == "audit":
        res = audit(home, root)
        output(args, res, render(res))
        return 0
    if getattr(args, "action", None) == "add":
        return _cmd_add(args, home, root)
    raise CliError('usage: errorlimit rules audit | rules add "<rule>" [--everywhere]')
