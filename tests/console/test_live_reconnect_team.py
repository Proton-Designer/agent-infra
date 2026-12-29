"""CHAT-LIVE-RECONNECT, the team page Messages panel: fetching a thread reads it, so the catch-up after a reconnect only
fetches one the reader has on screen (not a hidden tab, not a panel scrolled out of view)."""

from __future__ import annotations

import asyncio

import pytest

from hub.rooms.service import dm_room_id
from tests.console.browser_page import find_browser
from tests.console.test_soft_nav import browser, qa
from tests.console.test_team_messages import team
from tests.delivery.conftest import Live, live  # noqa: F401

pytestmark = pytest.mark.serial  # a real browser

# keep hold of the page's streams: a "lagging" event makes live.js close one, open it again and catch up
STREAMS = "window.__es = []; const E = window.EventSource; window.EventSource = function (u) { const e = new E(u); window.__es.push(e); return e; };"
DROP = "window.__es.filter(e => e.url.endsWith('/dashboard/stream') && e.readyState !== 2).forEach(e => e.dispatchEvent(new Event('lagging')))"
BACK = "window.__es.some((e, i) => i >= window.__n && e.url.endsWith('/dashboard/stream') && e.readyState === 1)"
ON_SCREEN = "(() => { const r = document.querySelector('#msgfeed').getBoundingClientRect(); return r.bottom > 0 && r.top < innerHeight; })()"


def drive(exe: str, base: str, token: str, say, cursor) -> None:
    with browser(exe) as p:
        p.origin = base
        qa.login(p, base, token)
        p.send("Page.addScriptToEvaluateOnNewDocument", source=STREAMS)
        p.size(390, 500, True)
        p.goto(base + "/dashboard/work/teams/real1", 1.5)
        qa.until(p, "!!document.querySelector('#msgfeed [data-id]')", "the thread", 30.0)

        def reconnect() -> None:
            p.js("window.__n = window.__es.length")
            p.js(DROP)
            qa.until(p, BACK, "the stream to be back", 40.0)
            p.pump(2.0)

        def read_past(seq: int, what: str) -> None:
            qa.wait_for(lambda: (p.js("0"), cursor() >= seq)[1], 30.0, what, every=0.2)

        # scrolled out of view
        p.js("window.scrollTo(0, 0); document.querySelectorAll('main, .t-page').forEach(e => e.scrollTop = 0)")  # fmt: skip
        p.pump(0.5)
        assert not p.js(ON_SCREEN), "the panel should start below the fold"
        seq = say("while it was scrolled away")
        before = cursor()
        reconnect()
        assert cursor() == before, "a catch-up read a thread that was out of view"
        p.js("document.querySelector('#msgfeed').scrollIntoView()")
        read_past(seq, "the thread to be read once on screen")

        # a hidden tab
        p.js("Object.defineProperty(document, 'hidden', { configurable: true, get: () => true })")
        seq = say("while the tab was hidden")
        before = cursor()
        reconnect()
        assert cursor() == before, "a catch-up in a hidden tab read the thread"
        p.js("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
        read_past(seq, "the thread to be read once the tab is shown")


@pytest.mark.asyncio
async def test_a_catch_up_never_reads_a_thread_nobody_sees(live: Live):  # noqa: F811
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    c = await team(live.hub)
    sent = await c.post("/dashboard/work/teams/real1/messages", headers={"HX-Request": "true"}, data={"who": "", "body": "hello lead"})  # fmt: skip
    assert sent.status_code == 200
    db, room, loop = live.hub.db, dm_room_id("ayman", "real1-lead-1"), asyncio.get_running_loop()
    count = 0

    async def insert(body: str) -> int:
        nonlocal count
        count += 1
        async with db.write() as w:
            cur = await w.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,?,'real1-lead-1','text',?,'[]',strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                (f"01HZ{count:022d}", room, body),
            )
            return int(cur.lastrowid or 0)

    async def read() -> int:
        row = await db.fetchone("SELECT last_read_seq FROM members WHERE room_id=? AND agent_id='ayman'", (room,))  # fmt: skip
        assert row is not None
        return int(row["last_read_seq"])

    def run(coro):  # the hub's loop owns the database: the browser thread asks it
        return asyncio.run_coroutine_threadsafe(coro, loop).result(10)

    await asyncio.to_thread(drive, exe, live.base, live.hub.admin, lambda b: run(insert(b)), lambda: run(read()))  # fmt: skip
