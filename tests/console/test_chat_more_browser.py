"""NIGHT-7, item 3 in a real browser, laptop and phone: reading back does not move the page under the reader, a half-written message
stays with its chat, the search finds what was said, and on the phone the conversation has the screen, a tap shows a message's buttons
and the return key writes a new line."""

from __future__ import annotations

import datetime
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_board_owners_page import key
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

TEXT = (
    "Short one.",
    "The report is ready. It covers all three weeks and names what is still open.\n\n- the first part is done\n- the second waits for the figures\n- the third starts on Monday",
    "Can you look at the plan for `release 2` before noon? I moved the tests to the end.",
)
N = 170
FEED = "document.getElementById('feed')"
LINES = f"[...{FEED}.querySelectorAll('.mtext')].map(e => +e.textContent.match(/#(\\d+)$/)?.[1]).filter(n => !isNaN(n))"  # what this test itself sent has no number
BOX = "document.querySelector('#post-form textarea')"


def _fill(db: Path, room: str, other: str) -> None:
    start = datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=2)
    con = sqlite3.connect(db)
    with con:
        for i in range(N):
            con.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,?,?,?,?,?,?)",
                (f"01HZ{abs(hash(room)) % 10**6:06d}{'Z' * 12}{i:04d}", room, "ayman" if i % 4 == 3 else other, "text",
                 f"{TEXT[i % 3]} #{i}" if i != 20 else f"the pineapple question #{i}", "[]",
                 (start + datetime.timedelta(minutes=17 * i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")),
            )  # fmt: skip
        con.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages WHERE room_id=?) WHERE room_id=? AND agent_id='ayman'", (room, room))  # fmt: skip
    con.close()


def test_the_chat_tab_in_a_browser() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="chat-more-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub: Any = None
    browser: Any = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        people = ("pal", "sam", "research-duet", "night-lead")
        for a in people:
            qa.hub_cli(tmp, db, "agent", "create", a, "--kind", "sdk_worker", "--tier", "local")
        con = sqlite3.connect(db)
        rooms = {a: "dm:" + ":".join(sorted(("ayman", a))) for a in people}
        with con:
            for a, r in rooms.items():
                con.execute("INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?, NULL, 'dm', 'ayman', '2026-01-01T00:00:00.000Z', 'all', 'admins')", (r,))  # fmt: skip
                for m in ("ayman", a):
                    con.execute("INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')", (r, m))  # fmt: skip
        con.close()
        for a, r in rooms.items():
            _fill(db, r, a)
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def wait(expr: str, what: str) -> None:
            qa.until(page, expr, what)

        def shot(name: str) -> None:
            if shots:
                page.shot(Path(shots) / f"chat-{name}.png")

        for width, height, mobile in ((1280, 900, False), (390, 844, True)):
            page.size(width, height, mobile)
            page.send("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=5)
            page.goto(f"{base}/dashboard/channels", 1.0)
            shot(f"{width}-list")
            assert page.js("Composer.touch()") is mobile
            page.click(f'.crow[data-id="{rooms["pal"]}"] .crl')
            # the page comes with the newest chat in it, on the phone behind the list: only the tapped one, on the screen, counts
            wait(
                f"document.getElementById('chat').dataset.landing === '0' && {FEED}.checkVisibility()"
                f" && document.querySelector('.cp')?.dataset.room === '{rooms['pal']}' && {LINES}.length >= 49",
                "the chat",
            )
            assert page.js(f"{LINES}.at(-1)") == N - 1
            wait(f"{FEED}.scrollHeight - {FEED}.scrollTop - {FEED}.clientHeight < 80", "the end")
            shot(f"{width}-open")
            assert page.js("document.documentElement.scrollWidth") <= width

            # reading back: what he looks at stays where it is, down to the first message
            page.js(f"{FEED}.style.scrollBehavior = 'auto'; 1")
            seen = page.js(
                f"(() => {{ const f = {FEED}; f.scrollTop = 320; const l = [...f.querySelectorAll('li.msg')].find(x => x.getBoundingClientRect().bottom > f.getBoundingClientRect().top); return [l.dataset.id, l.getBoundingClientRect().top]; }})()"
            )
            page.js("document.querySelector('.more-b').click(); 1")
            wait(f"{LINES}.length >= 99", "earlier ones")
            now = page.js(
                f"{FEED}.querySelector('[data-id=\"{seen[0]}\"]').getBoundingClientRect().top"
            )
            assert abs(now - seen[1]) <= 2, (seen, now)
            # nor when the read receipts of what stands above are drawn, which is a moment later
            page.js(f"{FEED}.querySelectorAll('.rcpt').forEach(r => r.remove()); 1")
            held = f"{FEED}.querySelector('[data-id=\"{seen[0]}\"]').getBoundingClientRect().top"
            before = page.js(held)
            page.js("Receipts.refresh(0); 1")
            wait(f"{FEED}.querySelectorAll('.rcpt').length > 3", "the receipts")
            assert abs(page.js(held) - before) <= 2, (before, page.js(held))
            # scrolling up is enough: each stretch comes by itself, until there is no more
            wait(
                f"({FEED}.scrollTop = 0, {LINES}[0] === 0 && !document.querySelector('.more-b'))",
                "the first message",
            )
            assert page.js(LINES) == list(range(N))  # all of them, once, in order

            # half a thought stays with its chat (its own words in each round: the first round's message is still in the chat)
            half = f"half a thought {width}"
            page.js(f"{BOX}.focus()")
            page.send("Input.insertText", text=half)
            if mobile:
                key(page, "Enter")
                assert page.js(f"{BOX}.value").startswith(half + "\n")  # not sent
                page.js("document.querySelector('[data-cp-back]').click(); 1")
                assert (
                    page.js("document.querySelector('.tabbar').getBoundingClientRect().height") > 0
                )
            page.js(f"document.querySelector('.crow[data-id=\"{rooms['sam']}\"] .crl').click(); 1")
            wait(
                f"document.querySelector('.cp')?.dataset.room === '{rooms['sam']}'", "another chat"
            )
            assert page.js(f"{BOX}.value") == ""
            # the panel keeps no empty style="": htmx would copy it on the next Back, and the browser refuses that (NIGHT-16)
            wait("!document.getElementById('cpane').hasAttribute('style')", "no style left")
            if not mobile:  # Back and forward between the two: a refused style is a page problem, asserted at the end
                for way, who in (("back", "pal"), ("forward", "sam")):
                    page.js(f"history.{way}(); 1")
                    wait(f"document.querySelector('.cp')?.dataset.room === '{rooms[who]}'", way)
            assert half in page.js(f"document.querySelector('.crow[data-id=\"{rooms['pal']}\"] .cdraft').textContent")  # fmt: skip
            if mobile:
                page.js("document.querySelector('[data-cp-back]').click(); 1")
                shot(f"{width}-draft")
            page.goto(f"{base}/dashboard/channels/{rooms['pal']}", 1.0)
            wait(f"({BOX} || {{value: ''}}).value.startsWith('{half}')", "it is still there")
            # straight to the arrow, the box was never touched: it must not move away under the press
            page.click("#post-form .cmp-send")
            wait(f"[...{FEED}.querySelectorAll('.mtext')].at(-1).textContent.includes('{half}')", "sent")  # fmt: skip
            assert page.js(f"{BOX}.value") == "" and page.js(f"localStorage.getItem('draft.{rooms['pal']}')") is None  # fmt: skip

            if mobile:
                assert page.js("getComputedStyle(document.querySelector('#post-form textarea')).fontSize") == "16px"  # fmt: skip
                assert (
                    page.js("getComputedStyle(document.querySelector('.tabbar')).display") == "none"
                )
                bar = "[...document.querySelectorAll('#feed .mact')].filter(e => e.offsetParent)"
                assert page.js(f"{bar}.length") == 0
                page.js(f"{FEED}.querySelector('li.msg:last-child .mtext').click(); 1")
                assert page.js(f"{bar}.length") == 1
                small = page.js(f"[...{bar}[0].querySelectorAll('button')].filter(b => b.getBoundingClientRect().height < 43.5).length")  # fmt: skip
                assert small == 0
                shot(f"{width}-buttons")
                page.js("document.querySelector('[data-cp-back]').click(); 1")

            # the search finds what was said and opens it there
            page.js("document.getElementById('rl-filter').focus()")
            page.send("Input.insertText", text="pineapple")
            wait("document.querySelectorAll('#cl-hits .ch-row').length === 4", "found")
            assert page.js("document.querySelector('.rl-none').hidden")
            assert page.js("[...document.querySelectorAll('#cl-hits .ch-row b')].map(b => b.textContent).sort()") == sorted(people)  # fmt: skip
            shot(f"{width}-found")
            page.js("[...document.querySelectorAll('#cl-hits .ch-row')].find(a => a.textContent.includes('sam')).click(); 1")  # fmt: skip
            wait("!!document.querySelector('#feed li.found')", "opened at it")
            box = page.js(f"(() => {{ const a = {FEED}.getBoundingClientRect(), b = document.querySelector('#feed li.found').getBoundingClientRect(); return [b.top >= a.top, b.bottom <= a.bottom]; }})()")  # fmt: skip
            assert box == [True, True]
            shot(f"{width}-at")
            page.js("document.querySelector('.jump').click(); 1")
            wait(f"!{FEED}.hasAttribute('data-past') && {LINES}.at(-1) === {N - 1}", "the newest")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
