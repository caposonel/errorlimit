from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from lib.core import CliError, read_json
from lib.shots import SETTLE, Browser

DEPTH, LIMIT_S, MOST, CHARS = 3, 90, 30, 8000
READ = """(() => {
  const sel = 'a[href],button,[role=button],[role=switch],[role=tab],[role=link],[role=menuitem],[role=checkbox],[role=radio],'
    + 'summary,select,input[type=button],input[type=submit],input[type=checkbox],input[type=radio]';
  const shown = e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden' && !e.closest('[aria-hidden=true],[inert]');
  const name = e => (e.getAttribute('aria-label') || e.innerText || e.title || (e.querySelector('img[alt]') || {}).alt || e.value || '')
    .replace(/\\s+/g, ' ').trim() || '(no name)';
  const place = e => e.closest('dialog,[role=dialog],[aria-modal=true]') ? 'dialog' : e.closest('footer') ? 'footer'
    : e.closest('header,nav') ? 'header' : '';
  window.__errorlimitTaps = [...document.querySelectorAll(sel)].filter(e => shown(e) && !e.disabled);
  const buttons = window.__errorlimitTaps.map(name), places = window.__errorlimitTaps.map(place);
  const hide = document.createElement('style');
  hide.textContent = '[data-errorlimit-hide]{display:none!important}';
  (document.head || document.documentElement).appendChild(hide);
  window.__errorlimitTaps.forEach(e => e.setAttribute('data-errorlimit-hide', ''));
  const text = document.body.innerText;
  window.__errorlimitTaps.forEach(e => e.removeAttribute('data-errorlimit-hide'));
  hide.remove();
  const lines = [...new Set(text.split('\\n').map(s => s.replace(/\\s+/g, ' ').trim()))];
  return {lines: lines.filter(Boolean), buttons, places, origin: location.origin};
})()"""
NO_SOCKETS = """(() => {
  const no = function () { throw new DOMException('no connections while errorlimit reads the screens', 'SecurityError') };
  for (const k of ['WebSocket', 'RTCPeerConnection', 'webkitRTCPeerConnection']) if (k in window) window[k] = no;
})()"""


class Walker(Browser):
    def __init__(self, origin: str) -> None:
        self.origin, self.blocked, self.told, self.moved = origin, set(), 10 ** 9, False
        super().__init__()
        try:
            self.call("Fetch.enable", patterns=[{"urlPattern": "*"}])
            self.call("Page.addScriptToEvaluateOnNewDocument", source=NO_SOCKETS)
            self.call("Browser.setDownloadBehavior", behavior="deny")
            self.call("Emulation.setDeviceMetricsOverride", width=390, height=844, deviceScaleFactor=1, mobile=True)
        except BaseException:
            self.close()
            raise

    def _tell(self, method: str, **params: object) -> None:
        self.told += 1
        self.ws.send(json.dumps({"id": self.told, "method": method, "params": params}))

    def _next(self) -> dict:
        msg = super()._next()
        params = msg.get("params", {})
        if msg.get("method") == "Fetch.requestPaused":
            req = params["request"]
            u = urllib.parse.urlparse(req["url"])
            if req["method"] in ("GET", "HEAD") and f"{u.scheme}://{u.netloc}" == self.origin:
                self._tell("Fetch.continueRequest", requestId=params["requestId"])
            else:
                self.blocked.add(f"{req['method']} {req['url']}")
                self._tell("Fetch.failRequest", requestId=params["requestId"], errorReason="BlockedByClient")
        elif msg.get("method") == "Page.frameNavigated" and not params["frame"].get("parentId"):
            self.moved = True
        elif msg.get("method") == "Page.javascriptDialogOpening":
            self._tell("Page.handleJavaScriptDialog", accept=False)
        return msg

    def read(self) -> dict:
        return self.call("Runtime.evaluate", expression=READ, returnByValue=True)["result"]["value"]

    def screen(self, url: str, taps: list[tuple[int, str]]) -> dict | None:
        self.call("Storage.clearDataForOrigin", origin=self.origin, storageTypes="all")
        self.load(url)
        seen = self.read()
        for i, name in taps:
            if seen["buttons"][i:i + 1] != [name]:
                return None
            self.step(f"window.__errorlimitTaps[{i}].click()")
            seen = self.read()
        return seen

    def step(self, expression: str) -> None:
        self.events, self.moved = [], False
        try:
            self.run(expression)
            self.run(SETTLE)
        except CliError:
            if not self.moved:
                raise
        if self.moved:
            while "Page.loadEventFired" not in self.events:
                self._next()
            self.run(SETTLE)


def head(taps: list[str]) -> str:
    return "after tapping " + " > ".join(f'"{t}"' for t in taps) if taps else "the start screen"


def walk(url: str) -> tuple[list[dict], set[str], list[str]]:
    u = urllib.parse.urlparse(url)
    browser = Walker(f"{u.scheme}://{u.netloc}")
    found, layouts, shown, queue, start, stopped, missed = [], {}, set(), [([], None)], time.monotonic(), "", []
    try:
        while queue and len(found) < MOST and time.monotonic() - start < LIMIT_S:
            taps, parent = queue.pop(0)
            names = [name for _, name in taps]
            try:
                seen = browser.screen(url, taps)
            except CliError as e:
                missed.append(f"{head(names)}: {e}")
                try:
                    browser.load(url)
                except CliError:
                    stopped = f"stopped early ({missed.pop()})"
                    break
                continue
            if not seen or seen["origin"] != browser.origin:
                continue
            layout = tuple(zip(seen["buttons"], seen["places"]))
            had = tuple(zip(parent["buttons"], parent["places"])) if parent else ()
            known = layout in layouts
            words = [w for w in seen["lines"] if w not in shown]
            same = layouts[layout] if known and parent and layout != had else None
            buttons = [] if known else [b for b in layout if b not in had]
            if parent and not (words or buttons or same):
                continue
            shown.update(words)
            found.append({"taps": names, "words": words, "buttons": buttons, "same": same})
            if not known:
                layouts[layout] = head(names)
                if len(taps) < DEPTH:
                    queue += [(taps + [(i, b[0])], seen) for i, b in enumerate(layout) if b in buttons]
    finally:
        browser.close()
    notes = [stopped] * bool(stopped) + ([f"{len(missed)} screen(s) not read ({missed[0]})"] if missed else [])
    return found, browser.blocked, notes


def app_config(root: Path) -> dict | None:
    launch = read_json(root / ".claude" / "launch.json", None)
    for conf in launch.get("configurations") or [] if isinstance(launch, dict) else []:
        if isinstance(conf, dict) and (conf.get("url") or conf.get("port")):
            return conf
    return None


def app_address(root: Path) -> str | None:
    conf = app_config(root)
    return str(conf.get("url") or f"http://localhost:{conf['port']}") if conf else None


def answers(url: str) -> bool:
    try:
        urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=5).close()
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError):
        return False
    return True


def screen_text(root: Path) -> tuple[str, str | None]:
    url = app_address(root)
    if not url:
        return "(no screen read: this project has no .claude/launch.json naming the app's address)", None
    if not answers(url):
        return (f"(no screen read: nothing answers at {url} (from .claude/launch.json))",
                f"screens: not read: nothing answers at {url} (from .claude/launch.json); start the app there and run "
                "gen-tests again so the test writer sees the words the app shows")
    start = time.monotonic()
    try:
        found, blocked, notes = walk(url)
    except CliError as e:
        return f"(no screen read: {e})", f"screens: not read at {url}: {e}"
    out = [f"Read at {url} on a phone-size screen (390 x 844), tapping every button up to {DEPTH} taps deep with the "
           "app's own data cleared each time; only GET requests to the app itself were let through, so nothing was "
           "sent anywhere. A later screen lists only words not "
           "shown above and the buttons its last tap added. Header, footer and dialog buttons are those inside the "
           "page's <header> or <nav>, <footer>, and dialog. Lines longer than 80 characters (sentences, not labels) "
           "are left out and counted."]
    for entry in found:
        new = "new " if entry["taps"] else ""
        words = " | ".join(w for w in entry["words"] if len(w) <= 80)
        words = words if len(words) <= 600 else words[:words.rfind(" | ", 0, 600)] + " | …"
        long = sum(len(w) > 80 for w in entry["words"])
        out.append(f"- {head(entry['taps'])}" + "".join(f"\n  {kind}: {items}" for kind, items in (
            (new + "words", " ".join(filter(None, [words, f"(and {long} longer line(s))" * bool(long)]))),
            *((new + f"{where} buttons".lstrip(), " | ".join(b for b, at in entry["buttons"] if at == where))
              for where in ("header", "", "footer", "dialog")),
            ("buttons", entry["same"] and f"the same as {entry['same']}")) if items))
    text = "\n".join(out + [f"({'; '.join(notes)})"] * bool(notes))
    text = text if len(text) <= CHARS else text[:CHARS] + f"\n(cut at {CHARS} characters)"
    line = (f"screens: {len(found)} read at {url} in {round(time.monotonic() - start)} s for the test writer"
            + (f"; {len(blocked)} request(s) blocked (they would have sent data or gone to another address)" if blocked else "")
            + "".join(f"; {n}" for n in notes))
    return text, line
