"""Run one of the tests/console/js pages in a headless Chromium-family browser and return what it wrote into #out (TASK-207).

The browser runs on the REAL clock and is asked, over the DevTools protocol, until the page says it is done. It used to run with
`--virtual-time-budget --dump-dom`, which dumps when a pretend clock runs out: there animation frames come at arbitrary points or
not at all (a dialog's "close" event arrives with the next frame), so a page that was merely waiting for the browser failed or
stayed PENDING, more often under load. Nothing here waits a fixed time: it returns as soon as the page is done."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

BROWSERS = (
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "microsoft-edge", "google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
)  # fmt: skip
DEADLINE_S = (
    90.0  # only a bound against a hung browser or page, far above what a loaded machine needs
)


def find_browser() -> str | None:
    for b in BROWSERS:
        if Path(b).exists() or shutil.which(b):
            return b
    return None


def _until(fn: Any, end: float, what: str, proc: subprocess.Popen[bytes]) -> Any:
    while True:
        value = fn()
        if value:
            return value
        if proc.poll() is not None:
            raise AssertionError(f"the browser exited ({proc.returncode}) while waiting for {what}")
        if time.monotonic() > end:
            raise AssertionError(f"timed out waiting for {what}")
        time.sleep(0.02)


def run_page(browser: str, page: Path, *flags: str) -> dict[str, Any]:
    """The page's result object, as soon as #out stops saying PENDING."""
    from websockets.sync.client import connect

    end = time.monotonic() + DEADLINE_S
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as prof:
        proc = subprocess.Popen(
            [browser, "--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check",
             "--disable-extensions", "--disable-sync", f"--user-data-dir={prof}", "--remote-debugging-port=0",
             *flags, page.as_uri()],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
        )  # fmt: skip
        try:
            port_file = (
                Path(prof) / "DevToolsActivePort"
            )  # written once the (loopback) port is open

            def port() -> str:
                return port_file.read_text().split("\n")[0] if port_file.exists() else ""

            number = _until(port, end, "the browser to start", proc)

            def target() -> str:
                url = f"http://127.0.0.1:{number}/json/list"
                with urllib.request.urlopen(url, timeout=10) as r:  # noqa: S310 (our own browser, loopback)
                    tabs = json.load(r)
                return next(
                    (
                        t["webSocketDebuggerUrl"]
                        for t in tabs
                        if t["type"] == "page" and t["url"].startswith("file:")
                    ),
                    "",
                )

            with connect(_until(target, end, "the page to open", proc), max_size=None) as ws:
                sent = [0]

                def evaluate(expression: str) -> Any:
                    sent[0] += 1
                    ws.send(
                        json.dumps(
                            {
                                "id": sent[0],
                                "method": "Runtime.evaluate",
                                "params": {"expression": expression, "returnByValue": True},
                            }
                        )
                    )
                    while True:
                        m = json.loads(ws.recv(timeout=max(1.0, end - time.monotonic())))
                        if m.get("id") == sent[0]:
                            return m.get("result", {}).get("result", {}).get("value")

                def finished() -> str:
                    text = evaluate("(document.getElementById('out') || {}).textContent")
                    return "" if text in (None, "PENDING") else str(text)

                return dict(json.loads(_until(finished, end, f"{page.name} to finish", proc)))
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
