from __future__ import annotations

import os
import re
import shlex

QUOTED = re.compile(r"\"(?:[^\"\\]|\\.)*\"|'[^']*'")
SEPARATOR = re.compile(r"\|\||&&|;|\||&|\n")
NAME = r"[A-Za-z_][A-Za-z0-9_]*"
VAR = re.compile(r"\$\{(" + NAME + r")\}|\$(" + NAME + r")")
HEREDOC = re.compile(r"<<(-?)\s*(['\"]?)(" + NAME + r")\2")
CONTROL = {"if", "then", "else", "elif", "fi", "for", "while", "until", "do", "done", "case", "esac", "select",
           "function", "{", "}", "!"}
SAFE_VALUE = re.compile(r"[^\"'$`\n\\]+" if os.name != "nt" else r"[^\"'$`\n]+")
EVAL_LETTERS, STDIN_LETTERS, ARG_LETTERS = {"sh": "c", "python": "cm", "perl": "eE", "ruby": "e", "node": "ep"}, \
    {"sh": "s"}, {"python": "WX"}
SCRIPT = re.compile(r"[^-\s]\S*\.(?:py|pyw|sh|bash|js|mjs|cjs|ts|pl|rb)")
FRESH_DIR = "$(mktemp -d)"
FRESH = re.compile(r"\s*(?:export\s+)?(" + NAME + r")=\"?\$\(mktemp -d(?: [-\w./ ]*)?\)\"?\s*")
MKTEMP_REDEFINED = re.compile(r"\bmktemp\s*\(\)|\b(?:alias|function)\s+mktemp\b")


def mask_quotes(text: str) -> str:
    text = QUOTED.sub(lambda m: m.group(0)[0] + "_" * (len(m.group(0)) - 2) + m.group(0)[-1], text)
    return re.sub(r"\d*>&\d*|&>>?", lambda m: " " * len(m.group(0)), text)


def program_given(kind: str, args: str) -> bool:
    try:
        toks = shlex.split(args)
    except ValueError:
        toks = args.split()
    for tok in toks:
        if tok == "-":
            return False
        if tok in ("--eval", "--print"):
            return kind == "node"
        if re.fullmatch(r"-[A-Za-z0-9]+", tok):
            for ch in tok[1:]:
                if ch in STDIN_LETTERS.get(kind, ""):
                    return False
                if ch in EVAL_LETTERS[kind]:
                    return True
                if ch in ARG_LETTERS.get(kind, ""):
                    break
        elif SCRIPT.fullmatch(tok):
            return True
    return False


def statements(command: str) -> list[tuple[str, str]]:
    out, start, sep = [], 0, ""
    for m in SEPARATOR.finditer(mask_quotes(command)):
        out.append((sep, command[start:m.start()]))
        sep, start = m.group(0), m.end()
    return out + [(sep, command[start:])]


def _substitute(text: str, known: dict[str, str]) -> str:
    def inside(m: re.Match) -> str:
        return known.get(m.group(1) or m.group(2), m.group(0))

    def bare(m: re.Match) -> str:
        value = known.get(m.group(1) or m.group(2))
        if value == FRESH_DIR:
            return f'"{value}"'
        return f"'{value}'" if value and not re.search(r"[\s*?\[]", value) else m.group(0)

    def piece(m: re.Match) -> str:
        s = m.group(0)
        return s if s.startswith("'") else VAR.sub(inside, s) if s.startswith('"') else VAR.sub(bare, s)

    return re.sub(QUOTED.pattern + "|" + VAR.pattern, piece, text)


def expand_assignments(command: str) -> str:
    known: dict[str, str] = {}
    out, sure, certain = [], True, True
    redefined = bool(MKTEMP_REDEFINED.search(command))
    for sep, stmt in statements(command):
        stmt = _substitute(stmt, known)
        out.append(sep + stmt)
        certain = sep in ("", ";", "\n") or (certain and sep == "&&")
        if fresh := FRESH.fullmatch(stmt):
            if sure and certain and not redefined:
                known[fresh.group(1)] = FRESH_DIR
            else:
                known.pop(fresh.group(1), None)
            certain = False
            continue
        try:
            toks = shlex.split(stmt)
        except ValueError:
            toks = stmt.split()
        if toks and (toks[0] in CONTROL or toks[0].startswith("(")) or "<<" in mask_quotes(stmt):
            sure = False
        words = toks[1:] if toks[:1] in (["export"], ["readonly"]) else toks
        pairs = [m.groups() for w in words if (m := re.match(r"(" + NAME + r")(\+?)=(.*)$", w, re.S))]
        if sure and certain and words and len(pairs) == len(words):
            for name, plus, value in pairs:
                if not plus and SAFE_VALUE.fullmatch(value):
                    known[name] = value
                else:
                    known.pop(name, None)
                    certain = False
            continue
        certain = certain and _enters_a_folder(toks)
        for name in [p[0] for p in pairs] + (toks[1:] if toks[:1] in (["unset"], ["read"], ["for"]) else []):
            known.pop(name, None)
    return "".join(out)


def _enters_a_folder(toks: list[str]) -> bool:
    from lib.bash_rules import windows_path  # noqa: WPS433 (bash_rules imports this module)
    return len(toks) == 2 and toks[0] == "cd" and os.path.isabs(there := windows_path(toks[1])) and os.path.isdir(there)


def drop_written_text(command: str) -> str:
    lines, out, i = command.split("\n"), [], 0
    while i < len(lines):
        line, masked = lines[i], mask_quotes(lines[i])
        out.append(line)
        i += 1
        m = HEREDOC.search(line)
        if not m or masked[m.start():m.start() + 2] != "<<":
            continue
        head = SEPARATOR.split(masked[:m.start()])[-1].split()
        if head[:1] not in (["cat"], ["tee"]) or "|" in masked[m.end():]:
            continue
        out[-1] = line[:m.start()] + line[m.end():]
        while i < len(lines) and (lines[i].rstrip("\r").lstrip("\t" if m.group(1) else "") != m.group(3)):
            i += 1
        i += 1
    return "\n".join(out)
