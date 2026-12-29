"""CONSOLE-TAB-INSTANT-2: the Chat page leaves out the rows of its closed folds (Agent-to-Agent, Archived), two thirds of its
size, and rooms-list.js fetches them when the fold is opened, searched or "select all"ed. What is on screen at first is as
before, a fetched row is the server's current one, and the fold holding the open chat still comes whole."""

from __future__ import annotations

import asyncio
import re
from typing import Any

import pytest

from hub.agents import service
from hub.console import chat
from tests.console.browser_page import find_browser
from tests.console.test_console import client, login
from tests.console.test_soft_nav import browser, qa, until
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.serial  # a real browser


async def world(h: Any) -> None:
    """Two agent-to-agent DMs the owner only watches, one room he archived."""
    for aid in ("alpha", "beta", "gamma", "delta"):
        await service.create_permanent(
            h.db, None, id=aid, kind="claude_code", tier="local", scopes=[]
        )
    async with h.db.write() as c:
        for rid, name, state in (
            ("dm-ab", "alpha-beta", None),
            ("dm-cd", "alpha-gamma", None),
            ("dm-ef", "alpha-delta", None),
            ("room-old", "old-plans", "archived"),
        ):
            await c.execute(
                "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy, console_state)"
                " VALUES (?, ?, ?, 'ayman', '2026-01-01T00:00:00.000Z', 'all', 'admins', ?)",
                (rid, name, "dm" if rid.startswith("dm") else "group", state),
            )
            for m in ("alpha", {"dm-cd": "gamma", "dm-ef": "delta"}.get(rid, "beta")):
                await c.execute(
                    "INSERT INTO members(room_id, agent_id, role, joined_at, notify, last_read_seq)"
                    " VALUES (?, ?, 'member', '2026-01-01T00:00:00.000Z', 'all', 0)",
                    (rid, m),
                )
    for rid in ("dm-ab", "dm-cd", "dm-ef"):
        await add_message(h, "alpha", room=rid, body="a private plan")
    await add_message(h, "alpha", room="room-old", body="long ago")


def fold(html: str, key: str) -> str:
    got = re.search(rf'<details class="rl-sec rl-fold cfold rl-{key}".*?</details>', html, re.S)
    assert got, key
    return got.group(0)


async def folds_of(h: Any) -> dict[str, list[str]]:
    view = await chat.chat_view(h.db, "ayman")
    return {f["key"]: [r["id"] for r in f["rows"]] for f in view["folds"]}


async def test_closed_folds_come_without_rows_and_the_fragment_has_them(hub):
    await world(hub)
    where = await folds_of(hub)
    assert "dm-ab" in where["a2a"] and "room-old" in where["archive"], where
    c = await login(hub)
    page = (await c.get("/dashboard/channels")).text
    for key, rid in (("a2a", "dm-ab"), ("archive", "room-old")):
        assert f'data-id="{rid}"' not in page
        assert f'data-lazy="/dashboard/chat/fold/{key}"' in fold(page, key)
        rows = await c.get(f"/dashboard/chat/fold/{key}")
        assert rows.status_code == 200 and f'data-id="{rid}"' in rows.text
        assert rows.text.count('class="rl-row crow') == len(where[key])
    assert "data-lazy" not in fold(page, "system")  # its alerts are part of the first view
    anon = client(hub.app)
    assert (await anon.get("/dashboard/chat/fold/archive")).status_code in (401, 403)
    assert (await c.get("/dashboard/chat/fold/agents")).status_code == 422


async def test_the_fold_holding_the_open_chat_comes_whole(hub):
    await world(hub)
    page = (await (await login(hub)).get("/dashboard/channels/room-old")).text
    archive = fold(page, "archive")
    assert "data-lazy" not in archive and re.search(r'class="rl-row crow[^"]* active"', archive)
    assert "data-lazy" in fold(page, "a2a")


IDS = "[...document.querySelectorAll('#rooms .rl-%s .rl-row')].map(r => r.dataset.id)"


def drive(exe: str, base: str, token: str, said: Any) -> None:
    with browser(exe) as p:
        p.origin = base
        p.size(390, 844, True)
        qa.login(p, base, token)

        def chats() -> None:
            p.goto(base + "/dashboard/channels", 1.0)

        # opening a fold brings its rows, with local times as the rest of the list
        chats()
        assert p.js(IDS % "a2a") == []
        p.js("document.querySelector('#rooms .rl-a2a summary').click()")
        until(p, f"{IDS % 'a2a'}.includes('dm-ab')", "the opened fold's rows")
        assert p.js("document.querySelector('#rooms .rl-a2a .ctime').textContent").strip()

        # a remembered-open fold fills itself on the next visit
        chats()
        until(p, f"{IDS % 'a2a'}.includes('dm-ab')", "the remembered fold's rows")
        p.js("localStorage.clear()")

        # a search finds a chat that was in neither fold on screen
        chats()
        p.js("(() => { const q = document.getElementById('rl-filter'); q.value = 'old-plans'; q.dispatchEvent(new Event('input', {bubbles: true})); })()")  # fmt: skip
        until(p, "[...document.querySelectorAll('#rooms .rl-row:not([hidden])')].some(r => r.dataset.id === 'room-old')", "the search hit")  # fmt: skip
        assert p.js("document.querySelector('#rooms .rl-archive').open") is True
        p.js("localStorage.clear()")

        # a search first, then "select all": only what the search shows is ticked
        chats()
        p.js("(() => { const q = document.getElementById('rl-filter'); q.value = 'gamma'; q.dispatchEvent(new Event('input', {bubbles: true})); document.querySelector('#rooms .rl-a2a .rl-selall').click(); })()")  # fmt: skip
        until(p, "document.querySelector('#rooms .rl-a2a .rl-check:checked') !== null", "ticked")
        assert p.js("[...document.querySelectorAll('#rooms .rl-check:checked')].map(c => c.value)") == ["dm-cd"]  # fmt: skip
        p.js("localStorage.clear()")

        # while the rows are on their way no bulk action can run; a failed load leaves nothing ticked and says why
        chats()
        p.js("window.__real = window.fetch; window.__go = null; window.fetch = (u, o) => new Promise((ok, no) => { window.__go = () => no(new Error('offline')); })")  # fmt: skip
        p.js("document.querySelector('#rooms .rl-a2a .rl-selall').click()")
        assert p.js("[...document.querySelectorAll('#rl-bar .rl-btn:not(.ghost)')].every(b => b.disabled)")  # fmt: skip
        # the fold is opened to show why, which tries once more: that fails too
        p.js("window.__held = window.__go; window.fetch = () => Promise.reject(new Error('offline')); window.__held()")  # fmt: skip
        until(
            p, "document.querySelector('#rooms .rl-a2a .rl-selall').checked === false", "unticked"
        )
        assert p.js("document.querySelector('#rooms .rl-a2a').open") is True
        assert "Could not load" in p.js(
            "document.querySelector('#rooms .rl-a2a .rl-list').textContent"
        )
        assert p.js("[...document.querySelectorAll('#rl-bar .rl-btn:not(.ghost)')].every(b => !b.disabled)")  # fmt: skip
        p.js("window.fetch = window.__real; document.querySelector('#rooms .rl-a2a').open = false")
        p.js("document.querySelector('#rooms .rl-a2a summary').click()")  # opening again retries
        until(p, f"{IDS % 'a2a'}.includes('dm-ab')", "the retry's rows")
        p.js("localStorage.clear()")

        # a search while a fold's rows are on their way says it is looking, never "nothing matches"; if they do not come it
        # says so in the list, and trying again finds what is there
        HOLD = "window.__real = window.fetch; window.__gos = []; window.fetch = (u, o) => new Promise((ok, no) => window.__gos.push([() => window.__real(u, o).then(ok, no), () => no(new Error('offline'))]))"  # fmt: skip
        SEEN = "[...document.querySelectorAll('#rooms .rl-none, #rooms .rl-later')].filter(e => e.getClientRects().length).map(e => e.innerText.trim())"  # fmt: skip
        FIND = "(() => { const q = document.getElementById('rl-filter'); q.value = '%s'; q.dispatchEvent(new Event('input', {bubbles: true})); })()"  # fmt: skip
        chats()
        p.js(HOLD)
        p.js(FIND % "gamma")
        assert p.js(SEEN) == ["Searching\u2026"]
        p.js("window.__gos.splice(0).forEach(g => g[1]())")
        until(p, f"{SEEN}.join().includes('could not be loaded')", "the failure shown")
        assert p.js(SEEN) == [
            "Some chats could not be loaded, so they were not searched. Try again"
        ]
        p.js(
            "window.fetch = window.__real; document.querySelector('#rooms .rl-later button').click()"
        )
        until(p, "[...document.querySelectorAll('#rooms .rl-row:not([hidden])')].some(r => r.dataset.id === 'dm-cd')", "found on retry")  # fmt: skip
        assert p.js(SEEN) == []
        p.js(FIND % "no-such-chat")
        assert p.js(SEEN) == ["Nothing matches that search."]
        p.js("localStorage.clear()")

        # "Done" before the rows arrive: nothing is ticked afterwards and the bulk bar stays away; likewise leaving select
        # mode from the menu
        for leave in ("rl-b-clear", "rl-select"):
            chats()
            p.js(HOLD)
            p.js("document.getElementById('rl-select').click()")
            p.js("document.querySelector('#rooms .rl-a2a .rl-selall').click()")
            p.js(f"document.getElementById('{leave}').click()")
            p.js("window.__gos.splice(0).forEach(g => g[0]())")
            until(p, f"{IDS % 'a2a'}.length === 3", "the rows")
            p.pump(0.3)
            assert p.js("document.querySelectorAll('#rooms .rl-check:checked').length") == 0, leave
            assert p.js("document.querySelector('#rooms .rl-a2a .rl-selall').checked") is False
            assert p.js("document.getElementById('rl-bar').hidden") is True, leave
            p.js("window.fetch = window.__real; localStorage.clear()")

        # "select all" on a closed fold selects its chats once they are here
        chats()
        p.js("document.querySelector('#rooms .rl-a2a .rl-selall').click()")
        until(p, "[...document.querySelectorAll('#rooms .rl-a2a .rl-check')].length > 0 && [...document.querySelectorAll('#rooms .rl-a2a .rl-check')].every(c => c.checked)", "all ticked")  # fmt: skip
        assert p.js("document.querySelector('#rooms .rl-a2a .rl-selall').checked") is True
        assert p.js("document.getElementById('rl-bar').hidden") is False
        assert p.problems == [], p.problems
        p.js("localStorage.clear()")

        # archive: every chat of a fold that was not on the page, through "select all" and the bulk bar
        chats()
        every_a2a = p.js("fetch('/dashboard/chat/fold/a2a').then(r => r.text()).then(t => [...new DOMParser().parseFromString('<ul>' + t + '</ul>', 'text/html').querySelectorAll('.rl-row')].map(r => r.dataset.id))")  # fmt: skip
        assert len(every_a2a) >= 3, every_a2a
        p.js("document.querySelector('#rooms .rl-a2a .rl-selall').click()")
        until(p, f"document.querySelectorAll('#rooms .rl-a2a .rl-check:checked').length === {len(every_a2a)}", "all of them ticked")  # fmt: skip
        p.js("window.__old = 1; document.getElementById('rl-b-archive').click()")
        until(p, "!window.__old && document.readyState === 'complete'", "the list again")
        p.pump(0.5)
        assert p.js(IDS % "a2a") == []
        said(every_a2a, "archived")

        # unarchive from a fetched row's own menu: its buttons work like a drawn one's
        p.js("document.querySelector('#rooms .rl-archive summary').click()")
        until(p, f"{IDS % 'archive'}.includes('room-old')", "the archive's rows")
        p.js("window.__old = 1; document.querySelector('#rooms .rl-row[data-id=room-old] [hx-post$=\"/unarchive\"]').click()")  # fmt: skip
        until(p, "!window.__old && document.readyState === 'complete'", "the list again")
        said(["room-old"], "visible")
        p.js("localStorage.clear()")

        # unarchive: all the rest at once, from a fold not on the page
        chats()
        assert p.js(IDS % "archive") == []
        p.js("document.querySelector('#rooms .rl-archive .rl-selall').click()")
        until(
            p,
            "document.querySelectorAll('#rooms .rl-archive .rl-check:checked').length > 0",
            "ticked",
        )
        p.js("window.__old = 1; document.getElementById('rl-b-unarchive').click()")
        until(p, "!window.__old && document.readyState === 'complete'", "the list again")
        said(every_a2a, "visible")


async def test_folds_load_when_needed_in_a_browser(live):
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    await world(live.hub)
    loop = asyncio.get_running_loop()

    async def states(ids: list[str]) -> list[str | None]:
        marks = ",".join("?" * len(ids))
        rows = await live.hub.db.fetchall(f"SELECT console_state FROM rooms WHERE id IN ({marks})", tuple(ids))  # fmt: skip
        assert len(rows) == len(ids), ids
        return [r["console_state"] for r in rows]

    def said(ids: list[str], want: str) -> None:  # every one of them, none skipped
        got = asyncio.run_coroutine_threadsafe(states(ids), loop).result(10)
        assert got == [want] * len(ids), (ids, got)

    await asyncio.to_thread(drive, exe, live.base, live.hub.admin, said)
