"""BOARD B: the new Home, and the projects on Work (NIGHT-1 item 37), in a real browser, at laptop and phone width: nothing
scrolls sideways, a panel takes the keyboard and gives it back, a refresh closes nothing and wipes nothing, delete asks once, undo works, and the content policy refuses nothing."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_board_owners_page import AT, OPEN, key
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

SIZES = ((1280, 900, False), (390, 844, True))
WIDE = "[...document.querySelectorAll('.nb, #hx-root, #t-drawer:not([hidden])')].every(e => e.scrollWidth <= e.clientWidth + 1)"
# what a finger is given on a phone, in the parts this page made
SMALL = """[...document.querySelectorAll('#hx-root button, #hx-root summary, #t-drawer:not([hidden]) button')]
  .filter(e => e.offsetParent && !e.closest('[popover]')).map(e => [e.id || e.textContent.trim().slice(0, 30), e.getBoundingClientRect().height])
  .filter(x => x[1] > 0 && x[1] < 43.5)"""


def test_the_new_home_in_a_browser() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="board-home-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        con = sqlite3.connect(db)
        with con:  # the throwaway hub takes no HUB_* from here
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")  # fmt: skip
            for pid, name, who in (("P1", "Garden shed", "pal"), ("P2", "Book the dentist", None)):
                con.execute(
                    "INSERT INTO goals(id, title, status, created_at, updated_at) VALUES (?,?,'active',?,?)",
                    (pid, name, "2026-01-01T00:00:00.000Z", "2026-01-01T00:00:00.000Z"),
                )
                con.execute("INSERT INTO project_info(goal_id, updated_at) VALUES (?, '')", (pid,))
                if who:
                    con.execute("INSERT INTO goal_assignees(goal_id, agent_id) VALUES (?,?)", (pid, who))  # fmt: skip
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def wait(expr: str, what: str) -> None:
            qa.until(page, expr, what)

        quiet = "!document.querySelector('.htmx-request, .htmx-settling, .htmx-swapping')"

        def refresh() -> None:  # the page's own 30 s refresh, now
            page.js("window.__root = document.getElementById('hx-root'); htmx.trigger(window.__root, 'refresh'); 1")  # fmt: skip
            wait(quiet, "settled")

        def focus_and_enter(css: str) -> None:
            wait(f'!!document.querySelector("{css}")', css)
            page.js(f'document.querySelector("{css}").focus()')
            key(page, "Enter")

        for width, height, mobile in SIZES:
            page.size(width, height, mobile)
            for name in ("home-next", "work"):  # Work last: the projects are there
                page.goto(f"{base}/dashboard/{name}", 1.0)
                if shots:
                    page.shot(Path(shots) / f"{name}-{width}.png")
                assert page.js("document.documentElement.scrollWidth") <= width, name
                assert page.js(WIDE), name
                if mobile:
                    assert page.js(SMALL) == [], name

            # the keyboard: into the panel on its Close, delete asks with Keep picked, Escape gives the row back
            opener = "#pr-P1"
            focus_and_enter(opener)
            wait(f"{AT} === 'hx-close'", "on Close")
            assert page.js("document.getElementById('t-drawer').scrollWidth <= document.getElementById('t-drawer').clientWidth + 1")  # fmt: skip
            assert page.js("document.getElementById('hx-sure').offsetParent === null")
            if mobile:
                assert page.js(SMALL) == []
            page.click("#hx-del")
            wait(f"{AT} === 'hx-keep'", "Keep is picked")
            page.click("#hx-keep")
            assert page.js("document.getElementById('hx-sure').offsetParent === null")
            refresh()
            assert page.js("!document.getElementById('t-drawer').hidden && !!document.getElementById('hx-panel')")  # fmt: skip
            key(page, "Escape")
            wait("document.getElementById('t-drawer').hidden && document.activeElement.matches('[data-drawer]')", "back")  # fmt: skip

            # half written stays
            focus_and_enter("[data-drawer='/dashboard/home-next/project/new']")
            wait(f"{AT} === 'np-name'", "in the words")
            page.js("document.getElementById('np-name').value = 'half a thought'; 1")
            refresh()
            assert page.js("document.getElementById('np-name').value") == "half a thought"
            key(page, "Escape")
            wait("document.getElementById('t-drawer').hidden", "closed")

            # an open menu stays open over a refresh
            menu_button = page.js("document.getElementById('pr-P1').parentElement.querySelector('[data-qa=owner-pick]').id")  # fmt: skip
            focus_and_enter(f"#{menu_button}")
            wait(f"{OPEN} !== ''", "the menu")
            menu = page.js(OPEN)
            refresh()
            assert page.js(OPEN) == menu and page.js("document.getElementById('hx-root') === window.__root")  # fmt: skip
            key(page, "Escape")
            wait(f"{OPEN} === ''", "shut")

        # delete from the panel: it closes, the line offers Undo, and the project comes back
        page.size(1280, 900, False)
        page.goto(f"{base}/dashboard/work", 1.0)
        page.click("#pr-P1")
        wait("!!document.getElementById('hx-del')", "the panel")
        page.click("#hx-del")
        page.click("#hx-sure button[type=submit]")
        wait("document.getElementById('t-drawer').hidden && !document.getElementById('pr-P1') && !!document.getElementById('hx-toast')", "gone")  # fmt: skip
        page.click("#hx-toast button")
        wait("!!document.getElementById('pr-P1')", "back again")

        # giving an unowned one away from the panel, on Home, where it asks for him
        page.goto(f"{base}/dashboard/home-next", 1.0)
        wait("!!document.getElementById('st-g-assign-P2')", "the question at Now")
        page.click("#st-g-assign-P2")
        wait("!!document.querySelector('#t-drawer [data-qa=project-panel] [data-qa=owner-pick]')", "asks who")  # fmt: skip
        pick = page.js("document.querySelector('#t-drawer [data-qa=owner-pick]').id")
        menu = "om-" + pick.removeprefix("pk-")
        page.click(f"#{pick}")
        wait(f"{OPEN} === '{menu}'", "its menu")
        page.click(f"[id='{menu}-agent:pal']")
        wait("!!document.querySelector('#t-drawer [data-qa=project-panel]') && !document.querySelector('[data-key=\"assign:P2\"]') && !document.getElementById('st-g-assign-P2')", "given")  # fmt: skip

        # an agent's task added there opens in the side panel
        page.js("document.getElementById('hx-task').value = 'Call the dentist'; 1")
        page.click("#hx-addtask")
        wait("!!document.getElementById('pt-1')", "the task")
        page.click("#pt-1")
        wait("document.getElementById('t-drawer').textContent.includes('LOOSE TASK') && document.getElementById('t-drawer').textContent.includes('Call the dentist')", "opened")  # fmt: skip
        key(page, "Escape")
        wait("document.getElementById('t-drawer').hidden", "closed")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
