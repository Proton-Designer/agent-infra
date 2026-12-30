"""CHAT-LIVE-RECONNECT: in a real browser, on a throwaway hub that is really stopped, answers 502 for a moment (what Tailscale
Serve does during a deploy) and starts again, the open DM keeps up without a reload, and your own message never needs the
stream."""

from __future__ import annotations

import contextlib
import datetime
import json
import shutil
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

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


def _again(tmp: Path, db: Path, port: int, api: httpx.Client) -> Any:
    """Our hub back on the SAME port (the page knows no other). While it was down, a test running beside this one may have
    taken the port: ours then exits at once, so it is started again; `start_hub_free` cannot help, it picks a new port."""
    for _ in range(5):
        proc = qa.start_hub(tmp, db, port)
        qa.wait_for(lambda p=proc: p.poll() is not None or _up(api), READY_S, "the hub to be back", every=0.2)  # fmt: skip
        time.sleep(0.3)
        if proc.poll() is None:
            return proc
        time.sleep(1.0)
    raise AssertionError(
        f"the hub did not come back on port {port}: {(tmp / 'hub.log').read_text()[-500:]}"
    )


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
        hub = _again(tmp, db, port, api)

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


@contextlib.contextmanager
def _live_page(width: int, height: int, mobile: bool) -> Iterator[Any]:
    """A throwaway hub with one DM from an agent, and a signed-in browser of the given size. `restart()` takes the hub down
    behind a 502 and starts it again, running `while_down` on its database in between."""
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="chat-live-")).resolve()
    hubs: list[Any] = []
    browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        agent = qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")  # fmt: skip
        first, port = qa.start_hub_free(tmp, db)
        hubs.append(first)
        base = f"http://127.0.0.1:{port}"
        api = httpx.Client(base_url=base, timeout=10)

        def say(body: str) -> str:
            r = api.post("/v1/dm/ayman/messages", headers={"Authorization": f"Bearer {agent}"}, json={"body": body})  # fmt: skip
            r.raise_for_status()
            return r.json()["room_id"]

        room = say("seed")
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(width, height, mobile)

        def state(text: str) -> None:
            qa.until(page, f"(document.querySelector('#feed-state') || {{}}).textContent === {json.dumps(text)}", f"the state {text!r}", READY_S)  # fmt: skip

        def restart(while_down: Callable[[], None] = lambda: None) -> None:
            qa.stop(hubs.pop())
            gateway = Gateway(port)
            try:
                state("reconnecting…")
                while_down()
            finally:
                gateway.close()
            hubs.append(_again(tmp, db, port, api))
            state("live")

        yield SimpleNamespace(page=page, base=base, db=db, room=room, say=say, state=state, restart=restart)  # fmt: skip
    finally:
        qa.stop(browser)
        for h in hubs:
            qa.stop(h)
        shutil.rmtree(tmp, ignore_errors=True)


def test_a_reconnect_on_the_phone_list_marks_nothing_read() -> None:
    with _live_page(390, 844, True) as t:
        page = t.page

        def cursor() -> int:
            con = sqlite3.connect(t.db)
            try:
                return con.execute("SELECT last_read_seq FROM members WHERE room_id=? AND agent_id='ayman'", (t.room,)).fetchone()[0]  # fmt: skip
            finally:
                con.close()

        page.goto(f"{t.base}/dashboard/channels", 1.0)
        t.state("live")
        hidden = "document.querySelector('#feed').getClientRects().length === 0"
        assert page.js(hidden), "the phone landing shows the list, with the conversation hidden"
        t.say("nobody has looked at this")
        qa.until(page, "document.querySelector('#feed').textContent.includes('nobody has looked at this')", "the row", READY_S)  # fmt: skip
        before = cursor()
        t.restart()
        page.pump(2.0)
        assert cursor() == before, "a resync marked a conversation nobody saw as read"

        page.size(1440, 900, False)  # now it is on screen: it catches up, and that reads it
        assert not page.js(hidden)
        qa.wait_for(lambda: (page.js("0"), cursor() > before)[1], READY_S, "the shown conversation to be read", every=0.2)  # fmt: skip


def test_the_activity_feed_catches_up_after_a_reconnect() -> None:
    with _live_page(1440, 900, False) as t:
        page = t.page
        page.goto(f"{t.base}/dashboard/activity", 1.0)
        t.state("live")
        page.js("window.__same = 1")

        def write() -> None:  # in the database while the hub is down: no stream ever carries it
            con = sqlite3.connect(t.db)
            at = datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
            con.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,?,'pal','text','written while it was down','[]',?)", ("01HZ" + "W" * 22, t.room, at))  # fmt: skip
            con.commit()
            con.close()

        t.restart(write)
        rows = "[...document.querySelectorAll('#feed > li')].map(e => e.textContent)"
        qa.until(page, f"{rows}.some(t => t.includes('written while it was down'))", "the missed row", READY_S)  # fmt: skip
        got = page.js(rows)
        assert sum("written while it was down" in x for x in got) == 1, got
        assert sum("seed" in x for x in got) == 1, got
        assert "written while it was down" in got[0], "newest first"
        assert page.js("window.__same") == 1, "the page was reloaded"
