"""BOARD A: the Owners tab in a real browser, at laptop and phone width: nothing scrolls sideways, the owner menu works by
keyboard and stays open while a press redraws the page, and the content policy refuses nothing."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

SIZES = ((1280, 900, False), (390, 844, True))
KEYS = {"Enter": (13, "\r"), "Escape": (27, ""), " ": (32, " ")}
OPEN = "(document.querySelector('.n-pop:popover-open') || {}).id || ''"
AT = "document.activeElement.id"


def key(page: Any, name: str) -> None:
    code, text = KEYS[name]
    base = {"key": name, "windowsVirtualKeyCode": code}
    page.send("Input.dispatchKeyEvent", type="keyDown", **base, **({"text": text} if text else {}))
    page.send("Input.dispatchKeyEvent", type="keyUp", **base)


def pick(name: str) -> str:
    return f"[...document.querySelectorAll('[data-qa=owner-pick]')].find(b => b.getAttribute('aria-label').startsWith('Who owns {name}:'))"


def test_the_owners_tab_in_a_browser() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="board-owners-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        con = sqlite3.connect(db)
        with con:  # the throwaway hub takes no HUB_* from here
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','shadow','')")  # fmt: skip
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def wait(expr: str, what: str) -> None:
            qa.until(page, expr, what)

        for width, height, mobile in SIZES:
            page.size(width, height, mobile)
            page.goto(f"{base}/dashboard/board/owners", 1.0)
            if shots:
                page.shot(Path(shots) / f"owners-{width}.png")
            assert page.js("document.documentElement.scrollWidth") <= width
            assert page.js("[...document.querySelectorAll('.page, #bn-root')].every(e => e.scrollWidth <= e.clientWidth + 1)")  # fmt: skip
            # the tab strip is one line, scrolls by itself where it has to, and shows the open tab
            assert page.js("(() => { const s = document.querySelector('nav.n-tabs'), b = s.getBoundingClientRect(), a = s.querySelector('a.on').getBoundingClientRect(); return b.height < 50 && b.right <= innerWidth && a.left >= b.left && a.right <= b.right; })()")  # fmt: skip

            # keyboard: open, tick, the menu stays and keeps the place, Escape gives the button back
            button = page.js(f"{pick('Tenure')}.id")
            menu = button.replace("pk-", "om-")
            box = f"{menu}-agent:pal"
            page.js(f"document.getElementById('{button}').focus()")
            key(page, "Enter")
            wait(f"{OPEN} === '{menu}' && document.getElementById('{menu}').contains(document.activeElement)", "the menu")  # fmt: skip
            ticked = page.js(f"document.getElementById('{box}').checked")
            y = page.js("scrollY")
            page.js(f"document.getElementById('{box}').focus({{preventScroll: true}}); window.__old = document.getElementById('{box}'); 1")  # fmt: skip
            key(page, " ")
            wait(f"document.getElementById('{box}') !== window.__old && !document.querySelector('.htmx-request')", "redrawn")  # fmt: skip
            wait(f"{OPEN} === '{menu}' && {AT} === '{box}'", "the same place in the menu")
            assert page.js(f"document.getElementById('{box}').checked") != ticked
            assert abs(page.js("scrollY") - y) < 5  # the page did not jump
            rect = page.js(f"(r => [r.left, r.right, r.top, r.bottom])(document.getElementById('{menu}').getBoundingClientRect())")  # fmt: skip
            assert rect[0] >= 0 and rect[1] <= width and rect[2] >= 0 and rect[3] <= height, rect
            key(page, "Escape")
            wait(f"{OPEN} === '' && {AT} === '{button}'", "back on the button")

        # parts stay as he left them over a redraw, and the screen works again after a visit elsewhere
        page.size(1280, 900, False)
        page.js("HubNav.go('/dashboard/board')")
        wait("!!document.getElementById('board-root')", "the present page")
        page.js("HubNav.go('/dashboard/board/owners')")
        wait("!!document.getElementById('bn-root')", "the tab again")
        toggle = page.js("document.querySelector('.n-parts').id")
        page.click(f"#{toggle}")
        wait(f"document.getElementById('{toggle}').getAttribute('aria-expanded') === 'false'", "closed")  # fmt: skip
        page.click("#n-bell")
        wait("document.getElementById('n-bell').getAttribute('aria-pressed') === 'false'", "alerts off")  # fmt: skip
        page.click('[data-qa="rest"] [data-qa="owner-pick"]')
        wait(f"{OPEN} !== ''", "a menu after coming back")
        page.click(f"[id='{page.js(OPEN)}-agent:pal']")
        wait("document.querySelector('[data-qa=rest] [data-qa=owner-pick]').innerText.trim() === 'pal'", "picked")  # fmt: skip
        assert page.js(f"document.getElementById('{toggle}').getAttribute('aria-expanded')") == "false"  # fmt: skip
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
