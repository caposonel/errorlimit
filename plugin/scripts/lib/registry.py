from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

USER_AGENT = "errorlimit-registry-check/1.0 (+https://github.com/caposonel/errorlimit)"
SUSPICIOUS_AGE_DAYS = 30
_ALIASES = {
    "pypi": "pypi", "pip": "pypi", "pip3": "pypi", "python": "pypi", "uv": "pypi", "poetry": "pypi", "pipx": "pypi",
    "npm": "npm", "node": "npm", "pnpm": "npm", "yarn": "npm", "bun": "npm", "js": "npm",
    "crates": "crates", "crates.io": "crates", "cargo": "crates", "rust": "crates",
    "go": "go", "golang": "go", "goproxy": "go",
    "rubygems": "rubygems", "gem": "rubygems", "ruby": "rubygems",
}
_VALID = {
    "pypi": re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$"),
    "npm": re.compile(r"^(@[a-z0-9-~][a-z0-9-._~]*/)?[a-z0-9-~][a-z0-9-._~]*$"),
    "crates": re.compile(r"^[A-Za-z0-9_-]+$"),
    "go": re.compile(r"^[A-Za-z0-9.\-]+(/[\w.\-~]+)*$"),
    "rubygems": re.compile(r"^[A-Za-z0-9_.-]+$"),
}


def _result(**kw) -> dict:
    base = {"exists": None, "verdict": "unknown", "reason": "", "first_release": None,
            "last_release": None, "n_releases": None, "downloads": None, "deprecated": False}
    base.update(kw)
    return base


def _http_get(url: str, timeout: float, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                               **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        return exc.code, body


def _get_json(url: str, timeout: float, headers=None):
    status, body = _http_get(url, timeout, headers)
    if status == 404 or status == 410:
        return status, None
    if status >= 400:
        raise OSError(f"HTTP {status} from {urllib.parse.urlsplit(url).netloc}")
    return status, json.loads(body)


_ISO = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2}))?)?")


def parse_iso(value) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    m = _ISO.match(value.strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss = (int(g) if g else 0 for g in m.groups())
    try:
        return datetime(y, mo, d, hh, mm, ss, tzinfo=timezone.utc)
    except ValueError:
        return None


def normalize_name(ecosystem: str, raw: str) -> tuple:
    text = (raw or "").strip().strip("'\"")
    if not text:
        return "invalid", ""
    if "://" in text or text.startswith(("./", "../", "/", "~", "file:", "git+", ".")) or text.endswith(
            (".whl", ".tar.gz", ".zip", ".tgz", ".gem", ".crate")):
        return "path", text
    if ecosystem == "pypi":
        text = re.split(r"[\[<>=!~;@ ]", text, maxsplit=1)[0]
        name = re.sub(r"[-_.]+", "-", text).lower()
    elif ecosystem == "npm":
        body = text[1:] if text.startswith("@") else text
        body = body.split("@", 1)[0]
        name = ("@" + body) if text.startswith("@") else body
        name = name.lower()
    elif ecosystem in ("crates", "go", "rubygems"):
        name = text.split("@", 1)[0]
        if ecosystem == "rubygems":
            name = re.split(r"[:<>=~ ]", name, maxsplit=1)[0]
        if ecosystem == "crates":
            name = re.split(r"[<>=~ ]", name, maxsplit=1)[0]
    else:
        return "invalid", text
    if not name or not _VALID[ecosystem].match(name):
        return "invalid", name
    return "name", name



def _pypi(name: str, timeout: float) -> dict:
    status, data = _get_json(f"https://pypi.org/pypi/{name}/json", timeout)
    if data is None:
        return _result(exists=False, reason=f"not found on PyPI (HTTP {status})")
    info = data.get("info") or {}
    dates = sorted(f["upload_time_iso_8601"] for files in (data.get("releases") or {}).values()
                   for f in files if f.get("upload_time_iso_8601"))
    n_rel = sum(1 for files in (data.get("releases") or {}).values() if files)
    deprecated = any("Development Status :: 7 - Inactive" in c for c in info.get("classifiers") or [])
    downloads = None
    try:
        _, stats = _get_json(f"https://pypistats.org/api/packages/{name}/recent", min(timeout, 4.0))
        downloads = (stats or {}).get("data", {}).get("last_week")
    except (OSError, ValueError):
        downloads = None
    return _result(exists=True, first_release=dates[0] if dates else None, last_release=dates[-1] if dates else None,
                   n_releases=n_rel, downloads=downloads, deprecated=deprecated or bool(info.get("yanked")))


def _npm(name: str, timeout: float) -> dict:
    status, data = _get_json("https://registry.npmjs.org/" + urllib.parse.quote(name, safe="@"), timeout)
    if data is None:
        return _result(exists=False, reason=f"not found on npm (HTTP {status})")
    times = data.get("time") or {}
    versions = data.get("versions") or {}
    dates = sorted(v for k, v in times.items() if k not in ("created", "modified") and isinstance(v, str))
    latest = (data.get("dist-tags") or {}).get("latest")
    deprecated = bool((versions.get(latest) or {}).get("deprecated")) if latest else False
    downloads = None
    try:
        _, dl = _get_json("https://api.npmjs.org/downloads/point/last-week/" + urllib.parse.quote(name, safe="@"),
                          min(timeout, 4.0))
        downloads = (dl or {}).get("downloads")
    except (OSError, ValueError):
        downloads = None
    return _result(exists=True, first_release=times.get("created") or (dates[0] if dates else None),
                   last_release=dates[-1] if dates else times.get("modified"),
                   n_releases=len(versions) or len(dates), downloads=downloads, deprecated=deprecated)


def _crates(name: str, timeout: float) -> dict:
    status, data = _get_json(f"https://crates.io/api/v1/crates/{name}", timeout)
    if data is None:
        return _result(exists=False, reason=f"not found on crates.io (HTTP {status})")
    crate = data.get("crate") or {}
    versions = data.get("versions") or []
    dates = sorted(v["created_at"] for v in versions if v.get("created_at"))
    deprecated = bool(versions) and all(v.get("yanked") for v in versions)
    return _result(exists=True, first_release=crate.get("created_at") or (dates[0] if dates else None),
                   last_release=dates[-1] if dates else crate.get("updated_at"),
                   n_releases=len(versions) or None, downloads=crate.get("recent_downloads"), deprecated=deprecated)


def _go_escape(module: str) -> str:
    return "".join("!" + ch.lower() if ch.isupper() else ch for ch in module)


def _semver_key(v: str):
    nums = re.findall(r"\d+", v.split("-")[0])
    return [int(n) for n in nums[:3]] + [0] * (3 - len(nums[:3])), "-" not in v


def _go(name: str, timeout: float) -> dict:
    esc = _go_escape(name)
    status, body = _http_get(f"https://proxy.golang.org/{esc}/@v/list", timeout)
    if status in (404, 410):
        return _result(exists=False, reason=f"not found on proxy.golang.org (HTTP {status})")
    if status >= 400:
        raise OSError(f"HTTP {status} from proxy.golang.org")
    versions = sorted((v.strip() for v in body.splitlines() if v.strip()), key=_semver_key)
    first = last = None
    if versions:
        try:
            _, info = _get_json(f"https://proxy.golang.org/{esc}/@v/{versions[0]}.info", timeout)
            first = (info or {}).get("Time")
            _, info = _get_json(f"https://proxy.golang.org/{esc}/@v/{versions[-1]}.info", timeout)
            last = (info or {}).get("Time")
        except (OSError, ValueError):
            pass
    else:
        _, latest = _get_json(f"https://proxy.golang.org/{esc}/@latest", timeout)
        first = last = (latest or {}).get("Time")
    return _result(exists=True, first_release=first, last_release=last, n_releases=len(versions))


def _rubygems(name: str, timeout: float) -> dict:
    status, data = _get_json(f"https://rubygems.org/api/v1/gems/{name}.json", timeout)
    if data is None:
        return _result(exists=False, reason=f"not found on rubygems.org (HTTP {status})")
    first = last = None
    n_rel = None
    try:
        _, versions = _get_json(f"https://rubygems.org/api/v1/versions/{name}.json", timeout)
        dates = sorted(v["created_at"] for v in versions or [] if v.get("created_at"))
        first, last, n_rel = (dates[0], dates[-1], len(dates)) if dates else (None, None, 0)
    except (OSError, ValueError):
        pass
    return _result(exists=True, first_release=first, last_release=last, n_releases=n_rel,
                   downloads=data.get("downloads"))


_FETCHERS = {"pypi": _pypi, "npm": _npm, "crates": _crates, "go": _go, "rubygems": _rubygems}


def _verdict(res: dict, now: datetime) -> tuple:
    if res["exists"] is not True:
        return "unknown", res["reason"] or "lookup gave no answer"
    flags = []
    if res["n_releases"] is not None and res["n_releases"] <= 1:
        flags.append("single release")
    first = parse_iso(res["first_release"])
    if first is not None and now - first < timedelta(days=SUSPICIOUS_AGE_DAYS):
        flags.append(f"first release {max(0, (now - first).days)} days ago")
    if flags:
        return "suspicious", "; ".join(flags)
    bits = []
    if res["n_releases"] is not None:
        bits.append(f"{res['n_releases']} releases")
    if res["first_release"]:
        bits.append(f"first {str(res['first_release'])[:10]}")
    if res["last_release"]:
        bits.append(f"last {str(res['last_release'])[:10]}")
    if res["downloads"] is not None:
        bits.append(f"{res['downloads']} recent downloads")
    if res["deprecated"]:
        bits.append("flagged deprecated or inactive")
    return "known", ", ".join(bits) or "found in registry"


def registry_check(ecosystem: str, name: str, timeout: float = 8.0) -> dict:
    eco = _ALIASES.get((ecosystem or "").strip().lower())
    if eco is None:
        return _result(reason=f"unsupported ecosystem {ecosystem!r}", ecosystem=ecosystem, name=name)
    kind, clean = normalize_name(eco, name)
    if kind == "path":
        return _result(reason="not a registry name (local path or URL)", kind="path", ecosystem=eco, name=clean)
    if kind == "invalid":
        return _result(exists=False, reason=f"not a valid {eco} package name", kind="invalid", ecosystem=eco, name=clean)
    try:
        res = _FETCHERS[eco](clean, timeout)
    except (OSError, ValueError, TimeoutError) as exc:
        res = _result(reason=f"lookup failed: {type(exc).__name__}: {exc}")
    res.update(ecosystem=eco, name=clean, kind="name")
    res["verdict"], res["reason"] = _verdict(res, datetime.now(timezone.utc))
    return res
