"""Item 12: one ask bar in the top bar of every page. In a real browser: it is on Work, a send from there reaches Jarvis and its
answer line shows under the bar, what is typed stays across a move inside the app, Home has one bar and one answer place, and
Chat's own message box keeps the keys."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

BAR = ".top-ask #hm-cmd textarea"
ONE = "document.querySelectorAll('#hm-cmd').length === 1 && document.querySelectorAll('#hm-reply').length === 1"


def test_the_ask_bar_is_on_every_page_and_chat_keeps_its_keys() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="top-ask-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(
            tmp, db, "agent", "create", "jarvis-orch", "--kind", "sdk_worker", "--tier", "local"
        )
        with sqlite3.connect(
            db
        ) as c:  # the new Home, as he has it: one page with the other screens' bar
            c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        page.size(1440, 900, False)
        qa.login(page, base, owner)

        def sent(words: str) -> int:
            with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as c:
                return c.execute(
                    "SELECT count(*) FROM messages WHERE body = ?", (words,)
                ).fetchone()[0]

        def enter() -> None:
            for kind in ("keyDown", "keyUp"):
                page.send("Input.dispatchKeyEvent", type=kind, key="Enter", code="Enter", windowsVirtualKeyCode=13, text="\r")  # fmt: skip

        page.goto(base + "/dashboard/work", 1.0)
        qa.until(page, f"!!document.querySelector('{BAR}')", "the bar on Work")
        assert page.js("document.activeElement.tagName") == "BODY"  # it takes no focus by itself
        page.type_text(BAR, "kept across pages")
        page.js("document.querySelector('.nav a[href=\"/dashboard\"]').click(); 1")
        qa.until(
            page,
            "location.pathname === '/dashboard' && !!document.querySelector('main .hx')",
            "Home",
        )
        page.pump(0.5)
        assert page.js(ONE)
        assert page.js(f"document.querySelector('{BAR}').value") == "kept across pages"

        page.js("document.querySelector('.nav a[href=\"/dashboard/work\"]').click(); 1")
        qa.until(page, "location.pathname === '/dashboard/work' && !!document.querySelector('#hm-reply.top-reply')", "Work")  # fmt: skip
        assert page.js(ONE)
        page.js(f"document.querySelector('{BAR}').focus(); 1")
        enter()
        qa.until(page, f"document.querySelector('{BAR}').value === '' && !!document.querySelector('#hm-reply .hm-reply')", "the send")  # fmt: skip
        assert sent("kept across pages") == 1

        # a page nothing was sent from stays quiet when the hub's events ask the box to refresh (there is an answer to show)
        page.goto(base + "/dashboard/work", 1.0)
        page.js("htmx.trigger(document.getElementById('hm-reply'), 'refresh'); 1")
        page.pump(1.0)
        assert page.js("document.getElementById('hm-reply').childElementCount") == 0

        page.goto(base + "/dashboard/channels", 1.0)
        qa.until(page, f"!!document.querySelector('{BAR}')", "the bar on Chat")
        assert page.js("!document.activeElement.closest('.top-ask')")
        tall_bar = "document.querySelector('.top').getBoundingClientRect().height"
        loaded = page.js(
            tall_bar
        )  # the room held for the bar before it arrives is the room it takes
        page.js(
            "document.querySelector('.top-ask').innerHTML = '<div class=\\'top-ask-load\\'></div>'; 1"
        )
        assert abs(page.js(tall_bar) - loaded) <= 2, (page.js(tall_bar), loaded)
        page.size(390, 844, True)
        page.goto(base + "/dashboard/channels", 1.0)
        qa.until(page, f"!!document.querySelector('{BAR}')", "the bar on a phone")
        shown = "getComputedStyle(document.querySelector('.top-ask')).display !== 'none'"
        tall = page.js("document.querySelector('.top').getBoundingClientRect().height")
        assert not page.js(shown) and tall < 120, (
            tall
        )  # the page starts under the title and the counts
        page.click("[data-qa=ask-open]")
        assert page.js(shown)
        box = "(() => { const r = document.querySelector('.top-ask').getBoundingClientRect(); return r.bottom <= innerHeight - 60 && r.top > innerHeight / 2 && r.width > 300; })()"
        assert page.js(box)  # a sheet at the bottom, above the tabs
        assert page.js("document.activeElement.closest('.top-ask') !== null")
        page.click("[data-qa=ask-open]")
        assert not page.js(shown)
        page.goto(base + "/dashboard/work", 1.0)
        qa.until(page, f"!!document.querySelector('{BAR}')", "the bar on a phone")
        assert page.js("document.documentElement.scrollWidth") <= 390
        assert page.js(
            "!!document.querySelector('.cmp-btn svg.ic') && !/[\\u{1F4CE}\\u{1F3A4}]/u.test(document.body.innerText)"
        )
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
