"""NIGHT-1 item 25 in a real browser: the search works from the keyboard, opens a form on another page, and remembers."""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa
from tests.console.test_settings_browser import key

pytestmark = pytest.mark.serial  # a real browser

SEL = "(document.querySelector('#palette li.sel button span') || {}).textContent || ''"
GROUPS = "Array.from(document.querySelectorAll('#palette .grp')).map(e => e.textContent).join()"
FITS = "document.querySelector('#palette').getBoundingClientRect().right <= innerWidth && document.documentElement.scrollWidth <= innerWidth + 1"


def test_search_by_keyboard() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="search-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height, mobile in ((1280, 800, False), (390, 844, True)):
            page.size(width, height, mobile)
            page.goto(base + "/dashboard", 0.5)
            page.js("localStorage.removeItem('os-recent'); 1")
            assert page.js("Array.from(document.querySelectorAll('[data-act=palette]')).filter(b => b.offsetParent).length") == 1  # fmt: skip
            page.click("[data-act=palette]")
            assert page.js(GROUPS) == "Actions,Pages" and page.js(FITS), width
            page.type_text("#palette input", "new task")
            qa.until(page, f"{SEL} === 'New task'", "the action")
            key(page, "Enter")  # the form lives on Work: there first, then open
            qa.until(page, "location.pathname === '/dashboard/work' && !document.getElementById('t-drawer').hidden", "the form")  # fmt: skip
            page.goto(base + "/dashboard", 0.5)
            page.click("[data-act=palette]")
            assert page.js(GROUPS).startswith("Recent,") and page.js(SEL) == "New task"
            page.type_text("#palette input", "settings")
            qa.until(page, f"{SEL} === 'Settings: Source Ingestion'", "the pages")
            key(page, "ArrowDown")
            assert page.js(SEL) == "Settings: Agent rules"
            key(page, "Enter")
            qa.until(page, "location.pathname === '/dashboard/rules'", "gone there")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
