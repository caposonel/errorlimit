from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

CAVEAT = ("Leakage lint is heuristic: it matches text patterns, misses leakage it does not "
          "know and can flag correct code. It does not replace reading the method.")
_NUMBER = re.compile(r"[-+]?\$?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?%?")
_TEXT_LEAD = re.compile(r"^[\s:=|*_`\-–—]*(?:(?:is|was|of|are|=)\s+)?", re.I)
_TEXT_STOP = re.compile(r"\s*(?:\(|,|;|\||\s-\s|\.\s|\.$|$)")
_FIT = re.compile(r"\.(?:fit_transform|fit)\s*\(|\b(?:SimpleImputer|KNNImputer|IterativeImputer|StandardScaler|"
                  r"MinMaxScaler|RobustScaler|MaxAbsScaler|Normalizer)\s*\(")
_SPLIT = re.compile(r"\btrain_test_split\s*\(|\b(?:TimeSeriesSplit|KFold|StratifiedKFold|GroupKFold)\s*\(")
_FILTER = re.compile(r"\.(merge|join|dropna|query|drop_duplicates)\s*\(|\b(merge|concat)\s*\(")
_ROWCOUNT = re.compile(r"\bprint\s*\(|\blen\s*\(|\.shape\b|\blog(?:ger|ging)?\.\w+\s*\(|\brow[_ ]?count|\.count\(\)", re.I)



def run_script(script: Path, cwd: Path, timeout: float = 300.0) -> dict:
    script = Path(script)
    if script.suffix == ".py":
        cmd = [sys.executable, str(script)]
    else:
        cmd = [str(script)]
    try:
        proc = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)
    except OSError as exc:
        return {"data": None, "error": f"could not run {script}: {exc}", "stdout": "", "stderr": ""}
    except subprocess.TimeoutExpired:
        return {"data": None, "error": f"{script} timed out after {timeout}s", "stdout": "", "stderr": ""}
    data = _extract_json(proc.stdout)
    error = None
    if proc.returncode != 0:
        error = f"{script.name} exited {proc.returncode}: {(proc.stderr or proc.stdout).strip().splitlines()[-1:] or ''}"
    elif data is None:
        error = f"{script.name} printed no JSON object"
    return {"data": _flatten(data) if isinstance(data, dict) else data, "error": error,
            "stdout": proc.stdout, "stderr": proc.stderr}


def _extract_json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        pass
    for m in re.finditer(r"\{.*\}", text, re.S):
        try:
            return json.loads(m.group(0))
        except ValueError:
            continue
    return None


def _flatten(data: dict, prefix: str = "") -> dict:
    out = {}
    for key, value in data.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            out.update(_flatten(value, name + "."))
        else:
            out[name] = value
    return out



def _key_patterns(key: str) -> list:
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key).replace("_", " ").replace("-", " ").replace(".", " ")
    words = re.sub(r"\s+", " ", words).strip()
    variants = {key, words, words.lower()}
    pats = []
    for v in sorted(variants, key=len, reverse=True):
        esc = re.escape(v).replace(r"\ ", r"(?:[\s_\-]+(?:of|the|per|by|in|for|and)\b)*[\s_\-]*")
        pats.append(re.compile(r"(?<![A-Za-z0-9_])" + esc + r"(?![A-Za-z0-9_])", re.I))
    return pats


def first_number(text: str):
    for m in _NUMBER.finditer(text):
        tok = m.group(0)
        percent = tok.endswith("%")
        core = tok.rstrip("%").replace("$", "").replace(",", "")
        if core in ("", "+", "-") or not re.search(r"\d", core):
            continue
        try:
            value = float(core)
        except ValueError:
            continue
        decimals = len(core.split(".")[1].split("e")[0].split("E")[0]) if "." in core else 0
        return value, decimals, percent
    return None


def first_text(text: str) -> str:
    rest = _TEXT_LEAD.sub("", text, count=1)
    m = _TEXT_STOP.search(rest)
    rest = rest[:m.start()] if m else rest
    return rest.strip(" *_`'\".:").strip()


def parse_claims(markdown: str, computed: dict) -> dict:
    found = {}
    lines = markdown.splitlines()
    for key, value in computed.items():
        numeric = isinstance(value, (int, float)) and not isinstance(value, bool)
        for pat in _key_patterns(key):
            for i, line in enumerate(lines):
                m = pat.search(line)
                if not m:
                    continue
                rest = line[m.end():]
                if numeric:
                    num = first_number(rest)
                    if num is None:
                        continue
                    found[key] = {"line": i + 1, "number": num[0], "decimals": num[1], "percent": num[2],
                                  "raw": line.strip()}
                else:
                    text = first_text(rest)
                    if not text:
                        continue
                    found[key] = {"line": i + 1, "text": text, "raw": line.strip()}
                break
            if key in found:
                break
    return found



def _num_status(claimed: float, value: float, decimals, percent: bool, rel_tol: float, abs_tol: float) -> str:
    def close(a, b):
        return abs(a - b) <= max(abs_tol, rel_tol * abs(b))
    if close(claimed, value):
        return "match"
    if decimals is not None and close(round(value, decimals), claimed):
        return f"match (rounded to {decimals} decimals)"
    if percent and (close(claimed / 100.0, value) or close(round(value * 100.0, decimals or 0), claimed)):
        return "match (percent)"
    return "mismatch"


def _norm_text(text) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(text).lower()).strip()


def compare(computed: dict, claims: dict, rel_tol: float = 1e-6, abs_tol: float = 1e-9) -> dict:
    out = {"mismatches": [], "matches": [], "unchecked": []}
    for key, value in computed.items():
        claim = claims.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if not claim or claim.get("number") is None:
                out["unchecked"].append({"key": key, "computed": value, "reason": "no numeric claim found"})
                continue
            status = _num_status(claim["number"], float(value), claim.get("decimals"), claim.get("percent", False),
                                 rel_tol, abs_tol)
            entry = {"key": key, "claimed": claim["number"], "computed": value, "line": claim["line"],
                     "raw": claim["raw"], "status": status}
        elif value is None or isinstance(value, (list, tuple)):
            out["unchecked"].append({"key": key, "computed": value, "reason": "not a scalar"})
            continue
        else:
            if not claim or not claim.get("text"):
                out["unchecked"].append({"key": key, "computed": value, "reason": "no textual claim found"})
                continue
            same = _norm_text(claim["text"]) == _norm_text(value)
            entry = {"key": key, "claimed": claim["text"], "computed": value, "line": claim["line"],
                     "raw": claim["raw"], "status": "match" if same else "mismatch"}
        (out["mismatches"] if entry["status"] == "mismatch" else out["matches"]).append(entry)
    out["mismatches"].sort(key=lambda e: e["key"])
    return out



def _source_units(path: Path) -> list:
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    if path.suffix == ".ipynb":
        try:
            nb = json.loads(text)
        except ValueError:
            return []
        units = []
        for n, cell in enumerate(nb.get("cells") or [], 1):
            if cell.get("cell_type") == "code":
                src = cell.get("source") or []
                src = "".join(src) if isinstance(src, list) else str(src)
                units.append((f"{path}#cell{n}", src.splitlines()))
        return units
    return [(str(path), text.splitlines())]


def _iter_sources(paths) -> list:
    out = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            out.extend(sorted(f for f in p.rglob("*") if f.suffix in (".py", ".ipynb") and f.is_file()
                              and not any(part.startswith(".") or part in ("__pycache__", "node_modules")
                                          for part in f.relative_to(p).parts)))
        elif p.is_file():
            out.append(p)
    return out


def leakage_lint(paths) -> list:
    findings = []
    for path in _iter_sources(paths):
        for label, lines in _source_units(path):
            code = [(i, l) for i, l in enumerate(lines)
                    if not l.strip().startswith(("#", "import ", "from ", "def ", "class "))]
            splits = [i for i, l in code if _SPLIT.search(l)]
            first_split = splits[0] if splits else None
            for i, line in code:
                if _FIT.search(line):
                    if first_split is None:
                        findings.append({"severity": "note", "rule": "fit-without-split", "file": label, "line": i + 1,
                                         "message": f"{label}:{i + 1} fit/impute/scale call and no train/test split in this file"})
                    elif i < first_split:
                        findings.append({"severity": "warn", "rule": "fit-before-split", "file": label, "line": i + 1,
                                         "message": f"{label}:{i + 1} fit/impute/scale call precedes train_test_split at line {first_split + 1}"})
                m = _FILTER.search(line)
                if m:
                    op = m.group(1) or m.group(2)
                    window = [line] + lines[i + 1:i + 4]
                    if not any(_ROWCOUNT.search(w) for w in window):
                        findings.append({"severity": "warn", "rule": "no-row-count", "file": label, "line": i + 1,
                                         "message": f"{label}:{i + 1} {op}() has no row-count print within 3 lines"})
    return findings



def run_recompute(root: Path, script, claims, rel_tol: float = 1e-6, abs_tol: float = 1e-9,
                  lint_paths=None, timeout: float = 300.0) -> dict:
    root = Path(root).resolve()
    script_p = Path(script) if Path(script).is_absolute() else root / script
    claims_p = Path(claims) if Path(claims).is_absolute() else root / claims
    report = {"ok": False, "script": str(script_p), "claims": str(claims_p), "computed": {}, "mismatches": [],
              "matches": [], "unchecked": [], "lint": [], "caveat": CAVEAT, "errors": []}
    if not script_p.is_file():
        report["errors"].append(f"script not found: {script_p}")
    if not claims_p.is_file():
        report["errors"].append(f"claims file not found: {claims_p}")
    if report["errors"]:
        return report
    run = run_script(script_p, root, timeout)
    if run["error"]:
        report["errors"].append(run["error"])
    computed = run["data"] if isinstance(run["data"], dict) else {}
    report["computed"] = computed
    if computed:
        parsed = parse_claims(claims_p.read_text(encoding="utf-8-sig", errors="replace"), computed)
        report.update(compare(computed, parsed, rel_tol, abs_tol))
    targets = [Path(p) if Path(p).is_absolute() else root / p for p in (lint_paths or [script_p.parent])]
    report["lint"] = leakage_lint(targets)
    report["ok"] = not report["mismatches"] and not report["errors"]
    return report


def render(report: dict) -> list:
    lines = []
    for e in report["errors"]:
        lines.append(f"ERROR {e}")
    for e in report["mismatches"]:
        lines.append(f"MISMATCH {e['key']}: claimed {e['claimed']} (line {e['line']}), computed {e['computed']}")
    for e in report["matches"]:
        lines.append(f"{e['status']} {e['key']}: {e['computed']}")
    for e in report["unchecked"]:
        lines.append(f"unchecked {e['key']}: computed {e['computed']} ({e['reason']})")
    if report["lint"]:
        lines.append("Leakage lint (heuristic):")
        lines.extend(f"  - [{f['severity']}] {f['message']}" for f in report["lint"])
    lines.append("Caveat: " + report["caveat"])
    return lines
