from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from lib.core import CliError
from lib.shell import SCREEN
from lib.screens import Walker, answers, app_config
from lib.shots import find_browser, size

COMMAND = json.loads(SCREEN)
MOTION = {"allow": "no-preference", "reduce": "reduce"}
START_S = 60
NOT_HERE = ("(not available here: {why}; write no screen check, test the rest of such an example the usual way and say "
            "in \"checks\" what was left out)")
PYTHON = """import json
import os
import subprocess


def look(spec):
    command = json.loads(os.environ.get("ERRORLIMIT_SCREEN") or "[]")
    assert command, "this test looks at the real screen; it runs through errorlimit (verify, gen-tests)"
    done = subprocess.run(command, input=json.dumps(spec), capture_output=True, text=True, encoding="utf-8", timeout=120)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)["value"]
"""
JAVASCRIPT = """import {execFileSync} from 'node:child_process';

function look(spec) {
  const [command, ...args] = JSON.parse(process.env.ERRORLIMIT_SCREEN || '[]');
  if (!command) throw new Error('this test looks at the real screen; it runs through errorlimit (verify, gen-tests)');
  return JSON.parse(execFileSync(command, args, {input: JSON.stringify(spec), encoding: 'utf8', timeout: 120000})).value;
}
"""
HELP = """Some examples are about what only a real screen shows: whether words fit on one line, sizes and positions,
movement and the device's "less motion" setting, colours as drawn, sideways scrolling. A test without a real page
(jsdom has no layout and no animation) cannot see these. For them a test calls `look(spec)`: errorlimit starts the app
from the project's .claude/launch.json, opens the page in the installed Chrome at the size and motion setting
given, runs the steps, and returns the value of the measure. Every look starts with empty storage; requests to other
addresses and every request that is not a GET are blocked, so nothing is sent anywhere.

Copy this function into each test file that looks (into the test file itself, not a helper: errorlimit then gives that
file's tests 60 seconds each instead of 10):
```{lang}
{code}```
spec: {{"page": "/" (a path in the app), "size": "360x640" (width x height), "motion": "allow" or "reduce",
"steps": ["JavaScript run in the page in order before the measure, e.g. a click on a button found by its words"],
"measure": "one JavaScript expression run in the page last; look() returns its value (JSON); for several statements
write (async () => {{ ...; return value }})()"}}. A step or measure that throws makes the test fail with its message.
Ways to measure: the lines a text takes are the distinct `top` values of `range.getClientRects()` for a Range over the
element; movement is an element's getBoundingClientRect().left, then again after `await new Promise(r =>
setTimeout(r, 1000))`; a colour as drawn is getComputedStyle(element).color; sideways scrolling is
document.documentElement.scrollWidth > innerWidth. Each look takes about 4 seconds: {timeout}. Use look() only for
what a real screen decides; test the rest of the example the usual way."""
TIMEOUT = {"python": "pytest needs nothing more", "javascript": "give each such test 60 seconds (vitest and jest: "
                                                                 "it(name, fn, 60000))"}


def app_command(conf: dict, port: int) -> list[str]:
    exe = str(conf["runtimeExecutable"])
    args, old, done = [str(a) for a in conf.get("runtimeArgs") or []], str(conf.get("port") or ""), False
    for i, arg in enumerate(args):
        for head in ("", "=", ":"):
            if old and arg.endswith(head + old) and (head or arg == old):
                args[i], done = arg[:len(arg) - len(old)] + str(port), True
    if not done:
        args += ["--"] * (Path(exe).stem.lower() == "npm" and "--" not in args) + ["--port", str(port)]
    return [shutil.which(exe) or exe, *args]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _stop(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    elif proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


@contextmanager
def app(folder: Path) -> Iterator[str]:
    conf = app_config(folder)
    if not conf:
        raise CliError(f"no .claude/launch.json in {folder} saying how to start the app or where it runs")
    if not conf.get("runtimeExecutable"):
        if not answers(str(conf["url"])):
            raise CliError(f"nothing answers at {conf['url']} and .claude/launch.json gives no command to start the app")
        yield str(conf["url"])
        return
    port = _free_port()
    u = urllib.parse.urlparse(str(conf.get("url") or f"http://localhost:{conf['port']}"))
    url = urllib.parse.urlunparse(u._replace(netloc=f"{u.hostname}:{port}"))
    argv = app_command(conf, port)
    sink = tempfile.TemporaryFile()
    try:
        proc = subprocess.Popen(argv, cwd=folder, stdout=sink, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                env={**os.environ, "PORT": str(port), "BROWSER": "none"}, start_new_session=os.name != "nt")
    except OSError as e:
        sink.close()
        raise CliError(f"the app did not start ({e}; command from .claude/launch.json: {' '.join(argv)})") from None
    try:
        deadline = time.monotonic() + START_S
        while not answers(url):
            ended = proc.poll()
            if ended is not None or time.monotonic() > deadline:
                sink.seek(0)
                last = [x for x in sink.read().decode("utf-8", "replace").splitlines() if x.strip()][-3:]
                why = f"it ended with exit code {ended}" if ended is not None else f"nothing answered at {url} in {START_S} s"
                raise CliError(f"the app did not start ({why}; command from .claude/launch.json: {' '.join(argv)})"
                               + "".join(f"\n  {x}" for x in last))
            time.sleep(0.2)
        yield url
    finally:
        _stop(proc)
        sink.close()


def _spec(spec: Any) -> tuple[str, list[int], str, list[str], str]:
    if not isinstance(spec, dict) or not isinstance(spec.get("measure"), str) or not spec["measure"].strip():
        raise CliError('the spec needs a measure: {"measure": "<a JavaScript expression run in the page>"}')
    motion, steps = spec.get("motion", "allow"), spec.get("steps", [])
    if motion not in MOTION:
        raise CliError(f'motion {motion!r}: write "allow" or "reduce"')
    if not isinstance(steps, list) or not all(isinstance(s, str) for s in steps):
        raise CliError("steps: a list of JavaScript lines, run in order")
    return str(spec.get("page") or "/"), size(str(spec.get("size") or "390x844")), motion, steps, spec["measure"]


def look(folder: Path, spec: Any) -> dict:
    page, (width, height), motion, steps, measure = _spec(spec)
    with app(folder) as base:
        url = urllib.parse.urljoin(base.rstrip("/") + "/", page.lstrip("/"))
        u = urllib.parse.urlparse(base)
        browser = Walker(f"{u.scheme}://{u.netloc}")
        try:
            browser.call("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1,
                         mobile=width < 768)
            browser.call("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": MOTION[motion]}])
            browser.load(url)
            for step in steps:
                browser.step(step)
            got = browser.call("Runtime.evaluate", expression=measure, awaitPromise=True, returnByValue=True, userGesture=True)
        finally:
            browser.close()
    if "exceptionDetails" in got:
        detail = got["exceptionDetails"]
        reason = (detail.get("exception") or {}).get("description") or detail.get("text", "error")
        raise CliError(f"the measure failed: {reason.splitlines()[0]}")
    return {"value": got["result"].get("value"), "address": url, "size": f"{width}x{height}", "motion": motion,
            "page_errors": browser.errors, "blocked": sorted(browser.blocked)}


def writer_help(root: Path, language: str) -> str:
    lang = "javascript" if language in ("javascript", "typescript") else language
    if lang not in TIMEOUT:
        return NOT_HERE.format(why=f"errorlimit has no look() for {language} tests yet")
    if not app_config(root):
        return NOT_HERE.format(why="this project has no .claude/launch.json saying how to start the app")
    try:
        find_browser()
    except CliError:
        return NOT_HERE.format(why="no Chrome is installed on this computer")
    return HELP.format(lang=lang, code=PYTHON if lang == "python" else JAVASCRIPT, timeout=TIMEOUT[lang])


def cmd_screen(args: Any) -> int:
    try:
        spec = json.loads(sys.stdin.read())
    except ValueError as e:
        raise CliError(f"the spec on standard input is not JSON ({e})") from None
    print(json.dumps(look(Path(getattr(args, "project", None) or Path.cwd()), spec)))
    return 0
