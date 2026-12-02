from __future__ import annotations

import json
import os
import re
import time
import zipfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from lib.core import CliError, load_rules_file

RULES_FILE = Path(".claude") / "source_rules.json"
TEXT = {".txt", ".md", ".csv", ".tsv", ".json", ".jsonl", ".eml", ".html", ".htm", ".log", ".xml"}
ZIPPED = {".xlsx": re.compile(r"xl/(sharedStrings|worksheets/[^/]+|comments\d*)\.xml"),
          ".docx": re.compile(r"word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml"),
          ".pptx": re.compile(r"ppt/(slides|notesSlides)/[^/]+\.xml")}
SHEETS = "xl/worksheets/"
WINDOW = 300
WINDOWS = 500
BIG_UNIT = 20000
NO_READER = "no text reader for"
WILD = re.compile(r"[*?]")
SHOW = 5
KEYS_SHOWN = 4
RELATED = 3
MAX_CHARS = 5000
BUDGET_S = 8.0
HEAD = ("errorlimit searched every place in .claude/source_rules.json for the keys in this message (code, not a "
        "choice; newest first):")
TAIL = ("Open the newest items that bear on the request before answering. \"Not found\" or \"no reply\" holds only "
        "for the places above, and only as far as their export age.")
HEADER_LINE = re.compile(r"^[\w-]+: ")
HASHED = re.compile(r"-[0-9a-f]{6}$")
ESCAPED = re.compile(r"\\(?:u([0-9a-fA-F]{4})|([nrt]))")
LINE_NUMBER = re.compile(r"^ *\d+(?:\t|→)", re.M)
ABSENT = re.compile(r"(?<![a-z])(?:no (?:reply|replies|response|answer|update|new (?:mail|e-?mails?|messages?))"
                    r"|not (?:found|received|arrived|on file|there|in (?:your|the) (?:inbox|mailbox|outlook|export))"
                    r"|nothing (?:new|has arrived|arrived|yet|so far|since)"
                    r"|(?:has|have)(?: not|n'?t) (?:arrived|replied|answered|come|sent|received)"
                    r"|(?:is|are)(?: not|n'?t) (?:there|in (?:your|the))|still (?:waiting|no\b)"
                    r"|did(?: not|n'?t) (?:reply|answer|send|arrive))(?![a-z])", re.I)
SENT_BACK = "errorlimit source check (sent back once):"
DRAFT_TOOLS = ("Write", "Edit", "MultiEdit")
MISSES_SHOWN = 6
MARK = 60
MARK_FILES = 2
MARK_NAME = 12


def count(n: int) -> str:
    return f"{n} file" if n == 1 else f"{n} files"


def load(root: Path) -> dict | None:
    return load_rules_file(root, RULES_FILE)[0]


def canon(text: str) -> str:
    return re.sub(r"\s+", "", text).upper()


def kinds(rules: dict) -> list[tuple[re.Pattern, dict[str, str], re.Pattern | None]]:
    out = []
    for k in rules.get("keys") or []:
        aliases = {a: canon(full) for a, full in (k.get("aliases") or {}).items()}
        alias_rx = re.compile(r"(?<![\w-])(%s)(?![\w-])" % "|".join(map(re.escape, aliases))) if aliases else None
        out.append((re.compile(k["pattern"]), aliases, alias_rx))
    return out


def keys_in(text: str, found_kinds: list) -> list[str]:
    hits: list[tuple[int, str]] = []
    for rx, aliases, alias_rx in found_kinds:
        hits += [(m.start(), canon(m.group(0))) for m in rx.finditer(text)]
        if alias_rx:
            hits += [(m.start(), aliases[m.group(1)]) for m in alias_rx.finditer(text)]
    return list(dict.fromkeys(k for _, k in sorted(hits)))


def candidates(asked: list[str], found_kinds: list) -> re.Pattern:
    spelled = [r"\s*".join(map(re.escape, k)) for k in asked]
    spelled += [re.escape(a.upper()) for _, aliases, _ in found_kinds for a, full in aliases.items() if full in asked]
    return re.compile("|".join(spelled))


def unit_keys(unit: str, maybe: re.Pattern, found_kinds: list) -> set[str]:
    up = unit.upper()
    if len(up) != len(unit) or len(unit) <= BIG_UNIT:
        return set(keys_in(unit, found_kinds)) if maybe.search(up) else set()
    here: set[str] = set()
    for i, m in enumerate(maybe.finditer(up)):
        if i >= WINDOWS:
            break
        here |= set(keys_in(unit[max(0, m.start() - WINDOW):m.end() + WINDOW], found_kinds))
    return here


def file_text(path: Path) -> tuple[str | None, str]:
    suffix = path.suffix.lower()
    try:
        if suffix in TEXT:
            raw = path.read_bytes()
            if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
                return raw.decode("utf-16"), ""
            try:
                return raw.decode("utf-8-sig"), ""
            except UnicodeDecodeError:
                return raw.decode("latin-1"), "not UTF-8, read byte by byte"
        if suffix in ZIPPED:
            parts = []
            with zipfile.ZipFile(path) as z:
                for n in z.namelist():
                    if not ZIPPED[suffix].fullmatch(n):
                        continue
                    data = z.read(n)
                    if n.startswith(SHEETS) and b"<is>" not in data and b't="str"' not in data:
                        continue
                    parts.append(data.decode("utf-8"))
            return " ".join(parts), ""
    except (zipfile.BadZipFile, KeyError, UnicodeDecodeError) as exc:
        return None, type(exc).__name__
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc.strerror or exc}"
    return None, f"{NO_READER} {suffix or 'files without a suffix'}"


def literal_dir(pattern: str) -> str:
    parts = pattern.split("/")[:-1]
    head = []
    for p in parts:
        if WILD.search(p):
            break
        head.append(p)
    return "/".join(head)


def walk(root: Path, top: str, cache: dict[str, list[str]]) -> list[str]:
    if top not in cache:
        found = []
        for here, dirs, names in os.walk(root / top):
            dirs[:] = [d for d in dirs if d != ".git"]
            rel = Path(here).relative_to(root).as_posix()
            found += [f"{rel}/{n}" if rel != "." else n for n in names]
        cache[top] = sorted(found)
    return cache[top]


def place_files(root: Path, place: dict, cache: dict[str, list[str]]) -> list[Path]:
    from lib.hooks_guard import _glob_re
    globs = place.get("glob") or []
    skip = re.compile(place["skip"]) if place.get("skip") else None
    seen: dict[str, None] = {}
    for pattern in [globs] if isinstance(globs, str) else globs:
        rx = re.compile(_glob_re(pattern).pattern, re.I)
        for rel in walk(root, literal_dir(pattern), cache):
            name = rel.rsplit("/", 1)[-1]
            if rx.match(rel) and not name.startswith("~$") and not (skip and skip.search(rel)):
                seen[rel] = None
    return [root / rel for rel in seen]


def when(value: str, now: datetime) -> str:
    try:
        moment = datetime.fromisoformat(value.strip())
    except ValueError:
        return ""
    return value.strip()[:16] if moment <= now + timedelta(days=1) else ""


def unit_date(unit: str, date_rx: re.Pattern, now: datetime) -> str:
    m = date_rx.search(unit)
    return when(m.group(1), now) if m else ""


def age_line(root: Path, place: dict, now: datetime) -> str:
    stamp = place.get("stamp")
    if not stamp:
        return ""
    path = root / stamp
    if not path.is_file():
        return f"export file {stamp} is missing, so its age is unknown"
    written = datetime.fromtimestamp(path.stat().st_mtime)
    minutes = int((now - written).total_seconds() // 60)
    age = f"{minutes // 60} h {minutes % 60} min" if minutes >= 60 else f"{minutes} min"
    limit = place.get("max_age_minutes")
    if limit and minutes > int(limit):
        refresh = f" Refresh: {place['refresh']}" if place.get("refresh") else ""
        return (f"export {age} old (written {written:%Y-%m-%d %H:%M}), over its {limit} min limit: anything newer "
                f"is not in these counts.{refresh}")
    return f"export {age} old (written {written:%Y-%m-%d %H:%M})"


def scan(root: Path, rules: dict, asked: list[str], found_kinds: list, now: datetime, marks: bool = False) -> list[dict]:
    started = time.monotonic()
    budget = float(rules.get("budget_seconds") or BUDGET_S)
    want = set(asked)
    maybe = candidates(asked, found_kinds)
    cache: dict[str, list[str]] = {}
    out = []
    for place in rules.get("places") or []:
        files = place_files(root, place, cache)
        split = re.compile(place["split"], re.M) if place.get("split") else None
        date_rx = re.compile(place["date"], re.M) if place.get("date") else None
        from_rx = re.compile(place["from"], re.M) if place.get("from") else None
        globs = place.get("glob") or ""
        top = literal_dir(globs if isinstance(globs, str) else globs[0] if globs else "")
        res = {"name": place.get("name") or str(globs), "top": f"{top}/" if top else "", "total": len(files),
               "searched": 0, "unreadable": [], "hits": {k: [] for k in asked}, "units": Counter(),
               "with": {k: Counter() for k in asked}, "age": age_line(root, place, now),
               "show": int(place.get("show") or rules.get("show") or SHOW)}
        shared: Counter = Counter()
        for path in files:
            if time.monotonic() - started > budget:
                res["stopped"] = budget
                break
            res["searched"] += 1
            rel = path.relative_to(root).as_posix()
            body, why = file_text(path)
            if why:
                res["unreadable"].append((rel, why))
            text = rel + "\n" + (body or "")
            if marks and split:
                shared.update({opening(u) for u in split.split(body or "")} - {""})
            if not maybe.search(text.upper()):
                continue
            in_file: set[str] = set()
            units = split.split(text) if split else [text]
            for unit in units:
                here = unit_keys(unit, maybe, found_kinds)
                for k in here & want:
                    in_file.add(k)
                    res["units"][k] += 1
                    res["with"][k].update(here - {k})
            if not in_file:
                continue
            messages = split.split(body or "") if split else units
            dated = [(d, u) for d, u in ((unit_date(u, date_rx, now), u) for u in messages) if d] if date_rx else []
            newest = max(dated)[0] if dated else "" if date_rx or body is None and not path.exists() else (
                f"{datetime.fromtimestamp(path.stat().st_mtime):%Y-%m-%d %H:%M}")
            last_from = from_rx.findall(text) if from_rx else []
            row = {"date": newest, "path": rel[len(res["top"]):] if rel.startswith(res["top"]) else rel, "rel": rel,
                   "from": re.sub(r"\s*<[^>]*>", "", last_from[-1]).strip().strip('"') if last_from else "",
                   "name": path.name, "units": [u for _, u in sorted(dated)] if marks and split else []}
            for k in in_file:
                res["hits"][k].append(row)
        for row in {id(r): r for rows in res["hits"].values() for r in rows}.values():
            row["lines"] = [m if shared[m] <= MARK_FILES else "" for m in map(opening, row.pop("units"))]
        out.append(res)
    return out


def render(asked: list[str], found: list[dict], cut: int, keys_shown: int = KEYS_SHOWN) -> str:
    lines = [HEAD]
    for key in asked[:keys_shown]:
        lines.append(f"{key}:")
        together: Counter = Counter()
        units = 0
        for res in found:
            show = max(0, res["show"] - cut)
            hits = sorted(res["hits"][key], key=lambda r: r["date"], reverse=True)
            together.update(res["with"][key])
            units += res["units"][key]
            searched = (f"{res['searched']} of {count(res['total'])} searched, stopped at {res['stopped']:g} s"
                        if res.get("stopped") else f"{count(res['total'])} searched")
            newest = f", newest {hits[0]['date']}" if hits and hits[0]["date"] else ""
            age = f"; {res['age']}" if res["age"] else ""
            shown = f", shown {min(show, len(hits))} of {len(hits)}" if hits else ""
            where = f" in {res['top']}" if hits and res["top"] else ""
            lines.append(f"- {res['name']}: {count(len(hits))}{newest}{shown}{where} ({searched}{age})")
            for row in hits[:show]:
                who = f" | last from {row['from']}" if row["from"] else ""
                lines.append(f"  {row['date'] or 'no date'} | {row['path']}{who}")
        near = [f"{k} ({n} of {units})" for k, n in together.most_common(RELATED) if n >= 2]
        if near:
            lines.append(f"  Named in the same messages or files as {key}: {', '.join(near)}")
    if len(asked) > keys_shown:
        rest = [f"{k} {count(sum(len(r['hits'][k]) for r in found))}" for k in asked[keys_shown:]]
        lines.append(f"Keys shown {keys_shown} of {len(asked)}; the others, counts only: {', '.join(rest)}")
    for res in found:
        files = res["unreadable"]
        if files:
            failed = [rel for rel, w in files if not w.startswith(NO_READER)]
            names = ("; ".join(failed[:3]) + (f"; and {len(failed) - 3} more" if len(failed) > 3 else "")) if failed else ""
            why = "; ".join(f"{w} {n}" for w, n in Counter(w for _, w in files).most_common())
            lines.append(f"Not fully read in {res['name']}: {count(len(files))} ({why}){': ' + names if names else ''}. "
                         "Files no reader opens are searched by name only.")
    lines.append(TAIL)
    return "\n".join(lines)


def note(root: Path, prompt: str, now: datetime | None = None) -> list[str]:
    try:
        rules = load(root)
        if not rules:
            return []
        found_kinds = kinds(rules)
        asked = keys_in(prompt, found_kinds)
        if not asked:
            return []
        found = scan(root, rules, asked, found_kinds, now or datetime.now())
    except (CliError, OSError, re.error, KeyError, TypeError, ValueError) as exc:
        return [(f"errorlimit: the source search failed ({type(exc).__name__}: {exc}); nothing was searched for "
                 "this message.")[:600]]
    limit = int(rules.get("max_chars") or MAX_CHARS)
    most = max([res["show"] for res in found] or [0])
    tries = [(cut, KEYS_SHOWN) for cut in range(most + 1)] + [(most, k) for k in range(KEYS_SHOWN - 1, 0, -1)]
    for cut, keys in tries:
        text = render(asked, found, cut, keys)
        if len(text) <= limit:
            return [text]
    return [text[:limit - 40].rsplit("\n", 1)[0] + "\n(cut at the size limit)"]


def words(text: str) -> str:
    text = LINE_NUMBER.sub("", ESCAPED.sub(lambda m: chr(int(m.group(1), 16)) if m.group(1) else
                                           "\t" if m.group(2) == "t" else "\n", text))
    return " ".join(re.findall(r"\w+", text.lower()))


def opening(unit: str) -> str:
    body = words(" ".join(line for line in unit.splitlines() if line.strip() and not HEADER_LINE.match(line.strip())))
    return body[:MARK] if len(body) >= MARK else ""


def flat(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\\\\", "/").replace("\\", "/")).lower()


def seen(events: list[dict]) -> tuple[str, str]:
    results = [e for e in events if e.get("kind") == "result"]
    inputs = flat(" ".join(json.dumps(e.get("input") or {}, ensure_ascii=False) for e in results))
    written = [v for e in results for v in (e.get("input") or {}).values() if isinstance(v, str)]
    return inputs, words("\n".join([*(str(e.get("text") or "") for e in results), *written]))


def saw(line: str, outputs: str) -> bool | None:
    return line in outputs if line else None


def opened(row: dict, inputs: str, outputs: str) -> bool:
    name = flat(Path(row["name"]).stem)
    by_name = bool(HASHED.search(name)) or len(name) >= MARK_NAME
    return (by_name and name in inputs) or any(saw(line, outputs) for line in row.get("lines") or [])


def coverage(found: list[dict], places: list[dict], keys: list[str], inputs: str, outputs: str) -> list[dict]:
    out = []
    for key in keys:
        for res, place in zip(found, places):
            rows = sorted(res["hits"][key], key=lambda r: r["date"], reverse=True)
            if not rows:
                continue
            used = [r for r in rows if opened(r, inputs, outputs)]
            out.append({"key": key, "place": res["name"], "n": len(rows), "any": bool(used),
                        "stale": [r for r in used if r.get("lines") and saw(r["lines"][-1], outputs) is False],
                        "row": rows[0], "required": place.get("required", True) is not False})
    return out


def verdict(cov: list[dict], absence: bool) -> list[str]:
    out = []
    for c in cov:
        if absence and c["required"] and not c["any"]:
            out.append(f"nothing opened in {c['place']} ({count(c['n'])} name {c['key']}; newest "
                       f"{c['row']['date'] or 'undated'} {c['row']['path']})")
        out += [f"the newest message in {r['path']} ({r['date']}" + (f", from {r['from']}" if r["from"] else "") + ")"
                for r in c["stale"]]
    return list(dict.fromkeys(out))


def at_stop(root: Path, payload: dict, message: str, now: datetime | None = None) -> str | None:
    from lib.facts import session_events
    rules = load(root)
    path = payload.get("transcript_path")
    if not rules or not rules.get("stop_gate") or not path:
        return None
    events = session_events(Path(path))
    owners = [i for i, e in enumerate(events) if e["kind"] == "owner"]
    drafts = [json.dumps(e.get("input") or {}, ensure_ascii=False) for e in events[(owners[-1] if owners else 0):]
              if e.get("name") in DRAFT_TOOLS and str((e.get("input") or {}).get("file_path", "")).lower().endswith(".eml")]
    found_kinds = kinds(rules)
    keys = keys_in("\n".join([message, *drafts]), found_kinds)
    if not keys:
        return None
    found = scan(root, rules, keys, found_kinds, now or datetime.now(), marks=True)
    inputs, outputs = seen(events)
    misses = verdict(coverage(found, rules.get("places") or [], keys, inputs, outputs), bool(ABSENT.search(message)))
    if not misses:
        return None
    shown = "; ".join(misses[:MISSES_SHOWN]) + (f"; and {len(misses) - MISSES_SHOWN} more" if len(misses) > MISSES_SHOWN else "")
    return (f"{SENT_BACK} the answer names {', '.join(keys)}, and this session did not see: {shown}. Open them, "
            "or say in the answer why they do not bear on it, then answer again.")
