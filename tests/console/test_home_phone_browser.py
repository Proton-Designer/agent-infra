"""HOME-PHONE in a real browser at phone widths: one card, Later and Undo, an answer through the drawer's route, the refresh that
keeps screen and typed words, no sideways scrolling, and one press back to the old page."""

from __future__ import annotations

import json
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa
from tests.console.test_home_v3_browser import _seed

pytestmark = pytest.mark.serial  # a real browser

KEY = "document.querySelector('#ph-card .ph-c') && document.querySelector('#ph-card .ph-c').dataset.key"
# the answers of the card are inside it and above the bottom bar: never cut off
ASKED = "(() => { const m = document.querySelector('#ph-card .ph-mid'), h = m.querySelector('h3'); return h.getBoundingClientRect().bottom <= m.getBoundingClientRect().bottom + 1; })()"
# a question of three lines with four answers, as real ones often are
LONG = """(() => { const c = document.querySelector('#ph-card .ph-c'), h = c.querySelector('h3'), a = c.querySelector('.ph-choices');
  h.textContent = 'Who should take the Outreach Accountability first release?';
  while (a.children.length < 4) a.appendChild(a.lastElementChild.cloneNode(true)); return 1; })()"""
ANSWERS = """(() => { const c = document.querySelector('#ph-card .ph-choices').getBoundingClientRect(),
  b = document.getElementById('ph-ask').getBoundingClientRect(); return c.height >= 44 && c.bottom <= b.top + 1; })()"""


@pytest.mark.parametrize(
    "width, height, asks", [(390, 844, 3), (320, 568, 40), (375, 667, 3), (430, 932, 0)]
)
def test_the_phone_home_in_a_browser(monkeypatch, width: int, height: int, asks: int) -> None:
    monkeypatch.setenv("HUB_ASK_OWNER", "1")  # a question with choices is answered on the card
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-home-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        _seed(db, max(asks, 4), asks)
        if asks:
            con = sqlite3.connect(db)
            with con:
                con.execute(
                    "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at)"
                    " VALUES ('Q1','pal','Green or plain label?','[\"Green\", \"Plain\"]','Plain','2099-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z')"
                )
            con.close()
        total = asks + 1 if asks else 0
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(width, height, True)
        # a computer carries and asks for nothing of the phone's
        sent = page.js("fetch('/dashboard/home-next').then(r => r.text())")
        assert (
            'id="ph-data" hidden data-say' not in sent
            and "data-card=" not in sent
            and 'data-qa="ph-wait"' in sent
        )
        page.goto(f"{base}/dashboard/home-next", 2.0)
        wide = "document.documentElement.scrollWidth"
        assert page.js(wide) <= width
        if not asks:
            assert page.js("document.getElementById('ph-say').textContent") == "All clear"
            qa.until(page, "!!document.querySelector('#ph-card .clear')", "all clear")
            assert page.js("document.getElementById('ph-all').hidden")
        else:
            qa.until(page, f"!!({KEY})", "a card")
            first = page.js(KEY)
            assert page.js(ANSWERS), "the answers are cut off"
            # larger text: still no sideways scrolling, and the answers stay in view
            page.js("document.documentElement.style.fontSize = '21px'; 1")
            assert page.js(wide) <= width and page.js(ANSWERS), "cut off with larger text"
            if height >= 667:  # on the shortest phones a long question scrolls
                page.js("document.documentElement.style.fontSize = '21px'; 1")
                page.js(LONG)
                assert page.js(ASKED), "the question is cut off with larger text"
            page.js("document.documentElement.style.fontSize = ''; 1")
            # one segment for each question up to ten, then the place in words
            bars = page.js("document.querySelector('#ph-card .ph-bars').textContent || document.querySelectorAll('#ph-card .ph-bars i').length")  # fmt: skip
            assert bars == (f"1 of {total}" if total > 10 else total)
            # Later only changes the order, and Undo puts it back
            page.click("#ph-card [data-ph-later]")
            qa.until(page, f"{KEY} && {KEY} !== {first!r}", "the next card")
            assert page.js("document.querySelectorAll('#ph-data [data-card]').length") == total
            page.click("#ph-undo")
            qa.until(page, f"{KEY} === {first!r}", "the first again")
            # the refresh keeps the card, the screen and the typed words
            page.js("document.getElementById('ph-text').value = 'half a thought'; document.querySelector('#ph-card .ph-c').dataset.mark = '1'; 1")  # fmt: skip
            page.click(".ph-segs [role=tab]:nth-child(2)")
            qa.until(page, "document.getElementById('ph-pages').scrollLeft > 100", "Today")
            page.js("window.htmx.ajax('GET', '/dashboard/home-next/body', {target: '#hx-root', swap: 'outerHTML'}).then(() => { window.__again = 1; }); 1")  # fmt: skip
            qa.until(page, "window.__again === 1", "the refresh")
            assert page.js("document.getElementById('ph-pages').scrollLeft") > 100
            assert page.js("document.getElementById('ph-text').value") == "half a thought"
            assert page.js("document.querySelector('#ph-card .ph-c').dataset.mark") == "1"
            page.click(".ph-segs [role=tab]:nth-child(1)")
            qa.until(page, "document.getElementById('ph-pages').scrollLeft < 5", "Now")
            # an answer goes the drawer's way, and the card moves on
            page.click("#ph-all")
            assert page.js("document.querySelectorAll('#ph-sheet-body .ph-row').length") == total
            page.js("[...document.querySelectorAll('#ph-sheet-body .ph-row')].find(b => b.textContent.includes('label')).click(); 1")  # fmt: skip
            qa.until(page, f"({KEY}) === 'ask:Q1'", "the question with choices")
            assert page.js(ANSWERS), "the answers are cut off"
            page.click("#ph-card .ph-choices form button")
            qa.until(page, f"({KEY}) && ({KEY}) !== 'ask:Q1'", "answered, the next one")
            assert page.js("document.querySelectorAll('#ph-data [data-card]').length") == total - 1
        # the one box as the scratch pad: a note goes the pad's way, and the pencil pressed again shows it
        page.click("#ph-mn")
        page.js("document.getElementById('ph-text').value = 'order a lamp'; document.getElementById('ph-ask').requestSubmit(); 1")  # fmt: skip
        qa.until(page, "document.getElementById('pad-list').textContent.includes('order a lamp')", "the note")  # fmt: skip
        page.click("#ph-mn")
        qa.until(page, "document.querySelector('.hx.ph-notes #scratch').offsetParent !== null || getComputedStyle(document.querySelector('.hx.ph-notes #scratch')).display !== 'none'", "the notes")  # fmt: skip
        page.click("#ph-ring") if page.js("!document.getElementById('ph-ring').hidden") else None
        page.js("document.getElementById('ph-sheet').hidden = true; 1")
        page.click("#ph-mj")  # the bar stays in reach under the notes
        assert page.js("!document.querySelector('.hx').classList.contains('ph-notes')")
        page.click(".ph-segs [role=tab]:nth-child(3)")
        qa.until(page, "!!document.querySelector('#ph-rest [data-qa=home-phone-old]')", "Teams")
        page.click("#ph-rest [data-qa=home-phone-old]")
        qa.until(page, "!document.getElementById('ph') && !!document.getElementById('needs')", "the old page")  # fmt: skip
        page.click("[data-qa=home-phone-new]")
        qa.until(page, "!!document.getElementById('ph')", "the screens again")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_box_keeps_the_words_until_the_hub_has_them_and_a_refusal_shows_on_the_card() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-box-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        _seed(db, 4, 3)
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(390, 844, True)
        page.goto(f"{base}/dashboard/home-next", 2.0)
        qa.until(page, f"!!({KEY})", "a card")
        words = "@nobody-here do not lose these words"
        page.type_text("#ph-text", words)
        page.click("#ph-ask [type=submit]")
        toast = "document.querySelector('#ph-toast span').textContent"
        qa.until(page, f"{toast}.startsWith('Not sent')", "the refusal")
        assert page.js("document.getElementById('ph-text').value") == words
        # the project has an owner already: the press is refused, and the card says so
        page.js(
            "window.htmx.ajax('POST', '/dashboard/home-next/give', {values: {project: 'P0', owner: 'agent:pal'},"
            " headers: {'x-home-card': 'assign%3AP0'}, target: '#hx-root'}); 1"
        )
        qa.until(
            page, "!!document.querySelector('#ph-card [data-qa=ph-error]')", "why, on the card"
        )
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


@pytest.mark.parametrize("width,height", [(390, 844), (1280, 800)])
def test_the_widgets_add_a_note_link_opens_the_scratch_pad(width: int, height: int) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-note-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        _seed(db, 4, 3)
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(width, height, width < 760)
        page.goto(f"{base}/dashboard/activity", 0.5)  # the widget's link opens the page anew
        page.goto(f"{base}/dashboard#scratch", 2.0)
        pad = "document.getElementById('scratch').getBoundingClientRect()"
        seen = f"(() => {{ const r = {pad}; return r.height > 0 && r.top < innerHeight && r.bottom > 0; }})()"
        qa.until(page, seen, "the scratch pad on screen")
        if width < 760:
            qa.until(page, "document.activeElement.id === 'ph-text'", "the box ready to type")
            assert page.js("document.getElementById('ph-text').placeholder") == "Add to scratch pad"
            page.type_text("#ph-text", "a note from the widget")
            page.click("#ph-ask [type=submit]")
            qa.until(page, "document.getElementById('pad-list').textContent.includes('a note from the widget')", "kept")  # fmt: skip
            # pressed again while Home is already open: only the address changes
            page.js(
                "document.getElementById('ph-mj').click(); history.replaceState(history.state, '', '/dashboard'); 1"
            )
            assert page.js("!document.querySelector('.hx.ph-notes')")
            page.js("location.hash = 'scratch'; 1")
            qa.until(page, "!!document.querySelector('.hx.ph-notes') && document.activeElement.id === 'ph-text'", "open again")  # fmt: skip
        else:
            assert page.js("!document.querySelector('.ph-notes') && getComputedStyle(document.getElementById('ph')).display === 'none'")  # fmt: skip
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


def test_a_change_while_a_card_is_on_its_way_still_reaches_the_phone() -> None:
    """The phone's words are asked for while the card's request is still out: they are waited for, not taken as arrived."""
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-race-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        _seed(db, 4, 3)
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(390, 844, True)
        page.goto(f"{base}/dashboard/home-next", 2.0)
        qa.until(page, f"!!({KEY})", "a card")
        said = "document.getElementById('ph-say').textContent"
        before = page.js(said)
        page.send("Network.enable")
        page.send("Network.emulateNetworkConditions", offline=False, latency=2000, downloadThroughput=-1, uploadThroughput=-1)  # fmt: skip
        page.click("#ph-card [data-ph-later]")  # the next card is asked for
        con = sqlite3.connect(db)
        with con:
            con.execute(
                "INSERT INTO owner_asks(id, asker_id, question, options, default_option, deadline, created_at)"
                " VALUES ('Q9','pal','Round or square?','[\"Round\", \"Square\"]','Round','2099-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z')"
            )
        con.close()
        page.js("document.getElementById('hx-root').dispatchEvent(new CustomEvent('htmx:afterSettle', {bubbles: true})); 1")  # fmt: skip
        qa.until(page, f"{said} !== {before!r}", "the new question counted", 15)
        assert not page.js("document.getElementById('ph').textContent.includes('Could not load')")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


# how far the words of an answer are from the middle of its button, in pixels
OFF_MIDDLE = """(() => { const a = document.querySelector('#ph-card .ph-choices a, #ph-card .ph-choices button'),
  s = a.querySelector('strong') || a.firstChild, r = document.createRange(); r.selectNodeContents(s);
  const w = r.getBoundingClientRect(), b = a.getBoundingClientRect();
  return Math.abs((w.top + w.bottom) / 2 - (b.top + b.bottom) / 2); })()"""


def test_the_words_of_an_answer_sit_in_the_middle_of_its_button_also_when_it_is_a_link() -> None:
    """ "Sign in again" is a link; its words stood at the top."""
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-link-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        _seed(db, 4, 1)
        out = {"account": "main", "name": "Plan 1", "signed_in": False, "first_end": None, "last_end": None}  # fmt: skip
        con = sqlite3.connect(db)
        with con:
            con.execute(
                "INSERT OR REPLACE INTO machines(host, last_report_at, metrics) VALUES ('mini', '2026-01-01T00:00:00.000Z', ?)",
                (json.dumps({"accounts": [out]}),),
            )
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = f"http://127.0.0.1:{port}"
        qa.login(page, page.origin, owner)
        page.size(390, 844, True)
        page.goto(f"{page.origin}/dashboard/home-next", 2.0)
        link = "document.querySelector('#ph-card .ph-choices a')"
        qa.until(page, f"!!{link}", "the card of the sign-in")
        assert page.js(f"{link}.textContent") == "Sign in again"
        assert page.js(OFF_MIDDLE) <= 2
        assert page.js(f"{link}.getBoundingClientRect().height") >= 44
        page.click("#ph-card [data-ph-later]")
        qa.until(page, "!!document.querySelector('#ph-card .ph-choices button') && !" + link, "a card with a button")  # fmt: skip
        assert page.js(OFF_MIDDLE) <= 2
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
