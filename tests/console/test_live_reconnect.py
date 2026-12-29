"""CHAT-LIVE-RECONNECT: in a real browser, on a throwaway hub that is really stopped, answers 502 for a moment (what Tailscale
Serve does during a deploy) and starts again, the open DM keeps up without a reload, and your own message never needs the
stream."""

from __future__ import annotations

import json
import shutil
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

READY_S = 90.0


class Gateway:
    """A 502 for everything, on the hub's own port, while the hub is down."""

    def __init__(self, port: int) -> None:
        seen = self.seen = []

        class Down(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                seen.append(self.path)
                self.send_response(502)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Down)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_the_open_dm_survives_a_hub_restart_and_your_own_send_needs_no_stream() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="chat-live-")).resolve()
    hub = browser = page = gateway = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        agent = qa.hub_cli(
            tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local"
        )
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        api = httpx.Client(base_url=base, timeout=10)

        def say(body: str) -> str:
            r = api.post(
                "/v1/dm/ayman/messages",
                headers={"Authorization": f"Bearer {agent}"},
                json={"body": body},
            )
            r.raise_for_status()
            return r.json()["room_id"]

        room = say("before the restart")
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(1440, 900, False)
        page.goto(f"{base}/dashboard/channels/{room}", 1.0)
        rows = "[...document.querySelectorAll('#feed li.msg .mtext')].map(e => e.textContent)"

        def shows(text: str) -> None:
            qa.until(
                page,
                f"{rows}.some(t => t.includes({json.dumps(text)}))",
                f"the row {text!r}",
                READY_S,
            )

        def state(text: str) -> None:
            qa.until(page, f"(document.querySelector('#feed-state') || {{}}).textContent === {json.dumps(text)}", f"the state {text!r}", READY_S)  # fmt: skip

        shows("before the restart")
        state("live")
        page.js("window.__same = 1")

        qa.stop(hub)
        hub = None
        gateway = Gateway(port)
        refused = gateway.seen
        qa.wait_for(
            lambda: (page.js("0"), any(p.startswith("/dashboard/stream") for p in refused))[1],
            READY_S, "the stream to meet the 502", every=0.2,
        )  # fmt: skip
        state("reconnecting…")
        gateway.close()
        gateway = None
        hub = qa.start_hub(tmp, db, port)
        qa.wait_for(lambda: _up(api), READY_S, "the hub to be back", every=0.2)

        say(
            "said while the page was cut off"
        )  # very likely before the stream is back: the catch-up must find it
        shows("said while the page was cut off")
        state("live")
        say("said after it came back")
        shows("said after it came back")

        # your own send, with the stream unreachable altogether
        page.send("Network.enable")
        page.send("Network.setBlockedURLs", urls=["*/dashboard/stream*"])
        page.goto(f"{base}/dashboard/channels/{room}", 1.0)
        shows("said after it came back")
        page.js("window.__same = 1")
        page.click("#post-form textarea")
        page.send("Input.insertText", text="mine, with no stream")
        height = "document.querySelector('#post-form').offsetHeight"
        before = page.js(height)
        page.js("document.querySelector('#post-form').requestSubmit()")
        shows("mine, with no stream")
        # the composer keeps the focus and its height, so the feed does not bounce after a send
        qa.until(page, "document.activeElement === document.querySelector('#post-form textarea')", "the focus back")  # fmt: skip
        assert abs(page.js(height) - before) <= 1, (before, page.js(height))

        got = page.js(rows)
        for text in ("before the restart", "said while the page was cut off", "said after it came back", "mine, with no stream"):  # fmt: skip
            assert sum(text in t for t in got) == 1, (text, got)
        assert page.js("window.__same") == 1, "the page was reloaded"
        assert page.js("[1,2,3,4,5,6,7,20].every((_, i) => { const d = window.Live.delay(i), s = [1,2,4,8,16,30,30,30][i] * 1000; return d >= s * 0.7 && d <= s; })")  # fmt: skip
    finally:
        if gateway:
            gateway.close()
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


def _up(api: httpx.Client) -> bool:
    try:
        return api.get("/dashboard/login").status_code < 500
    except httpx.HTTPError:
        return False
