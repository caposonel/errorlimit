from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

from lib.core import STATE_DIR, CliError, atomic_write, output, read_json, resolve_root, write_json

SIZES = [[390, 844], [1280, 800]]
BROWSERS = (
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
)
NAMES = ("chrome", "google-chrome", "chromium", "chromium-browser")
SETTLE = "document.fonts.ready.then(() => new Promise(r => setTimeout(r, 500)))"
FREEZE = ("document.getAnimations().forEach(a => { try { if (a.effect.getComputedTiming().iterations === Infinity) "
          "{ a.pause(); a.currentTime = 0 } else a.finish() } catch (e) {} })")
PAGE = "before-after.html"


def find_browser() -> str:
    for path in BROWSERS:
        if Path(path).is_file():
            return path
    for name in NAMES:
        found = shutil.which(name)
        if found:
            return found
    raise CliError("no Chrome found; shots need it")


class Socket:
    def __init__(self, url: str) -> None:
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=60)
        self.file = self.sock.makefile("rb")
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET {u.path} HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\n"
                           f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
        if b" 101 " not in self.file.readline():
            raise CliError("the browser refused the connection")
        while self.file.readline() not in (b"\r\n", b""):
            pass

    def send(self, text: str) -> None:
        data = text.encode()
        n = len(data)
        length = bytes([0x80 | n]) if n < 126 else bytes([0xFE]) + n.to_bytes(2, "big") if n < 65536 \
            else bytes([0xFF]) + n.to_bytes(8, "big")
        mask = os.urandom(4)
        masked = (int.from_bytes(data, "big") ^ int.from_bytes((mask * (n // 4 + 1))[:n], "big")).to_bytes(n, "big")
        self.sock.sendall(bytes([0x81]) + length + mask + masked)

    def recv(self) -> str:
        parts = []
        while True:
            head = self.file.read(2)
            if len(head) < 2 or head[0] & 0x0F == 8:
                raise CliError("the browser closed the connection")
            n = head[1] & 0x7F
            if n > 125:
                n = int.from_bytes(self.file.read(2 if n == 126 else 8), "big")
            parts.append(self.file.read(n))
            if head[0] & 0x80:
                return b"".join(parts).decode()

    def close(self) -> None:
        self.sock.close()


class Browser:
    def __init__(self, start_timeout: float = 30) -> None:
        self.profile = tempfile.mkdtemp(prefix="errorlimit-shots-")
        self.proc = subprocess.Popen([find_browser(), "--headless=new", "--remote-debugging-port=0",
                                      f"--user-data-dir={self.profile}", "--no-first-run", "--no-default-browser-check",
                                      "--hide-scrollbars", "--mute-audio", "--disable-extensions", "--disable-gpu",
                                      "--force-color-profile=srgb", "--disable-lcd-text",
                                      "--disable-font-subpixel-positioning", "about:blank"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.ws: Socket | None = None
        self.browser_url = ""
        try:
            port_file = Path(self.profile) / "DevToolsActivePort"
            deadline = time.time() + start_timeout
            while not (port_file.is_file() and "\n" in port_file.read_text()):
                if time.time() > deadline or self.proc.poll() not in (None, 0):
                    raise CliError("the browser did not start")
                time.sleep(0.1)
            port, path = port_file.read_text().split()[:2]
            self.browser_url = f"ws://127.0.0.1:{port}{path}"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            tab = json.load(opener.open(urllib.request.Request(f"http://127.0.0.1:{port}/json/new?about:blank",
                                                               method="PUT"), timeout=10))
            self.ws = Socket(tab["webSocketDebuggerUrl"])
            self.id = 0
            self.events: list[str] = []
            self.errors: list[str] = []
            self.call("Page.enable")
            self.call("Runtime.enable")
        except BaseException:
            self.close()
            raise

    def _next(self) -> dict:
        try:
            msg = json.loads(self.ws.recv())
        except (TimeoutError, socket.timeout):
            raise CliError("the page did not answer within 60 seconds") from None
        except OSError as e:
            raise CliError(f"the browser connection broke: {e}") from None
        if msg.get("method") == "Runtime.exceptionThrown":
            detail = msg["params"]["exceptionDetails"]
            self.errors.append(((detail.get("exception") or {}).get("description") or detail.get("text", "error"))
                               .splitlines()[0])
        if "method" in msg:
            self.events.append(msg["method"])
        return msg

    def call(self, method: str, **params: Any) -> dict:
        self.id += 1
        self.ws.send(json.dumps({"id": self.id, "method": method, "params": params}))
        while True:
            msg = self._next()
            if msg.get("id") == self.id:
                if "error" in msg:
                    raise CliError(f"{method}: {msg['error'].get('message')}")
                return msg.get("result", {})

    def run(self, expression: str) -> None:
        result = self.call("Runtime.evaluate", expression=expression, awaitPromise=True, userGesture=True)
        if "exceptionDetails" in result:
            detail = result["exceptionDetails"]
            reason = (detail.get("exception") or {}).get("description") or detail.get("text", "error")
            raise CliError(f"step failed: {expression}: {reason.splitlines()[0]}")

    def load(self, url: str) -> None:
        self.events, self.errors = [], []
        result = self.call("Page.navigate", url=url)
        if result.get("errorText"):
            raise CliError(f"could not open {url} ({result['errorText']}); is the app running there?")
        while "Page.loadEventFired" not in self.events:
            self._next()
        self.run(SETTLE)

    def shot(self, view: dict, width: int, height: int) -> tuple[bytes, list[str]]:
        self.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1,
                  mobile=width < 768)
        self.load(view["url"])
        for step in view["steps"]:
            self.run(step)
            self.run(SETTLE)
        self.run(FREEZE)
        return base64.b64decode(self.call("Page.captureScreenshot", format="png")["data"]), list(self.errors)

    def close(self) -> None:
        if self.ws:
            self.ws.close()
        kill = False
        try:
            Socket(self.browser_url).send(json.dumps({"id": 1, "method": "Browser.close"}))
        except Exception:
            kill = True
        code = (f"import sys; sys.path.insert(0, {str(Path(__file__).parents[1])!r}); from lib.shots import clean_profiles; "
                f"clean_profiles({self.profile!r}, kill={kill})")
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        for extra in (getattr(subprocess, "CREATE_BREAKAWAY_FROM_JOB", 0), 0):
            try:
                subprocess.Popen([sys.executable, "-I", "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, creationflags=flags | extra, start_new_session=os.name != "nt")
                break
            except OSError:
                continue


def clean_profiles(profile: str, top: Path | None = None, wait: float = 120, kill: bool = False) -> None:
    end = time.monotonic() + (0 if kill else wait)
    while Path(profile).exists() and time.monotonic() < end:
        shutil.rmtree(profile, ignore_errors=True)
        time.sleep(0.5)
    _stop_and_remove(Path(profile))
    for old in (top or Path(tempfile.gettempdir())).glob("errorlimit-shots-*"):
        st = old.stat()
        if time.time() - min(st.st_mtime, getattr(st, "st_birthtime", st.st_mtime)) > 3600:
            shutil.rmtree(old, ignore_errors=True)
            _stop_and_remove(old)


def _stop_and_remove(profile: Path) -> None:
    for _ in range(10 if profile.exists() and os.name == "nt" else 0):
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -like '*" + profile.name
                        + "*' -and $_.Name -match '^chrome\\.exe$' } | "
                        + "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }"],
                       capture_output=True, timeout=60)
        time.sleep(1)
        shutil.rmtree(profile, ignore_errors=True)
        if not profile.exists():
            break


def size(text: str) -> list[int]:
    match = re.fullmatch(r"(\d{2,5})x(\d{2,5})", text.strip().lower())
    if not match:
        raise CliError(f"size {text!r}: write width x height in pixels, e.g. 390x844")
    return [int(match[1]), int(match[2])]


def slug(name: str) -> str:
    return re.sub(r"[^\w-]+", "-", name).strip("-").lower() or "page"


def capture(folder: Path, views: list[dict], side: str) -> None:
    browser = Browser()
    try:
        for view in views:
            view[f"{side}_errors"] = []
            for width, height in view["sizes"]:
                last = None
                for _ in range(4):
                    png, errors = browser.shot(view, width, height)
                    if png == last:
                        break
                    last = png
                (folder / f"{slug(view['name'])}-{side}-{width}x{height}.png").write_bytes(png)
                view[f"{side}_errors"] += [e for e in errors if e not in view[f"{side}_errors"]]
    finally:
        browser.close()


def verdicts(folder: Path, view: dict) -> list[tuple[int, int, bool]]:
    out = []
    for width, height in view["sizes"]:
        name = f"{slug(view['name'])}-%s-{width}x{height}.png"
        out.append((width, height, (folder / (name % "before")).read_bytes() != (folder / (name % "after")).read_bytes()))
    return out


def picture(folder: Path, file: str) -> str:
    data = base64.b64encode((folder / file).read_bytes()).decode()
    return f'<img src="data:image/png;base64,{data}" alt="">'


def screen(width: int, height: int) -> str:
    return f"{'phone' if width < 768 else 'desktop'} {width} x {height}"


def write_page(folder: Path, views: list[dict]) -> Path:
    parts, moved = [], {True: [], False: []}
    for view in views:
        parts.append(f"<h2>{html.escape(view['name'])}</h2>")
        found = verdicts(folder, view)
        moved[any(c for _, _, c in found)].append(html.escape(view["name"]))
        for width, height, changed in found:
            name = f"{slug(view['name'])}-%s-{width}x{height}.png"
            parts.append(f"<h3>{screen(width, height).capitalize()}: {'changed' if changed else 'no visible change'}</h3>"
                         f'<div class="pair"><figure><figcaption>Before</figcaption>{picture(folder, name % "before")}'
                         f'</figure><figure><figcaption>After</figcaption>{picture(folder, name % "after")}</figure></div>')
        for side in ("before", "after"):
            if view.get(f"{side}_errors"):
                items = "".join(f"<li>{html.escape(e)}</li>" for e in view[f"{side}_errors"])
                parts.append(f"<p>Page errors {side}:</p><ul>{items}</ul>")
    page = folder / PAGE
    atomic_write(page, "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
                       "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
                       "<title>Before and after</title><style>"
                       "body{font-family:system-ui,sans-serif;font-size:16px;color:#000;background:#fff;margin:24px}"
                       "h1{font-size:24px}h2{font-size:20px;margin-top:40px}h3{font-size:16px}"
                       ".pair{display:grid;grid-template-columns:1fr 1fr;gap:16px;align-items:start}"
                       "figure{margin:0}figcaption{font-weight:bold;margin-bottom:4px}"
                       "img{max-width:100%;height:auto;border:1px solid #888}"
                       f"</style></head><body><h1>Before and after, {datetime.now():%Y-%m-%d %H:%M}</h1>"
                       + "".join(f"<p><b>{head}:</b> {', '.join(moved[key])}</p>" for key, head in
                                 ((True, "Changed"), (False, "No visible change")) if moved[key])
                       + "".join(parts) + "</body></html>")
    return page


def cmd_shots(args: Any) -> int:
    folder = resolve_root(args) / STATE_DIR / "shots"
    record = read_json(folder / "views.json", {}) or {}
    if args.side == "before":
        if not args.url:
            raise CliError("give the page address, e.g. errorlimit shots before http://localhost:5173")
        if record.get("after_taken"):
            for old in folder.glob("*.png"):
                old.unlink()
            record = {}
        folder.mkdir(parents=True, exist_ok=True)
        view = {"name": args.name, "url": args.url, "steps": args.do or [],
                "sizes": [size(s) for s in args.size] if args.size else SIZES}
        capture(folder, [view], "before")
        record["views"] = [v for v in record.get("views", []) if slug(v["name"]) != slug(args.name)] + [view]
        write_json(folder / "views.json", record)
        sizes = ", ".join(screen(w, h) for w, h in view["sizes"])
        errors = "".join(f"\npage error: {e}" for e in view["before_errors"])
        output(args, view, f"before: {args.name} ({args.url}) at {sizes}; now make the change, then run "
                           f"`errorlimit shots after`{errors}")
        return 0
    if args.url:
        raise CliError("after reuses the addresses and steps given to before; give no address")
    if not record.get("views"):
        raise CliError("no before shots; run `errorlimit shots before <address>` before making the change")
    capture(folder, record["views"], "after")
    record["after_taken"] = True
    write_json(folder / "views.json", record)
    page = write_page(folder, record["views"])
    lines, data = [], {"page": str(page), "views": []}
    for view in record["views"]:
        found = verdicts(folder, view)
        data["views"].append({"name": view["name"], "after_errors": view["after_errors"],
                              "sizes": [{"size": f"{w}x{h}", "changed": c} for w, h, c in found]})
        lines += [f"{view['name']}, {screen(w, h)}: {'changed' if c else 'no visible change'}" for w, h, c in found]
        lines += [f"{view['name']}, page error after: {e}" for e in view["after_errors"]
                  if e not in view.get("before_errors", [])]
    output(args, data, "\n".join(lines + [f"side by side: {page}"]))
    return 0
