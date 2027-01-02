"""Item 12: "+ Add" stands at the right end of the Agents tab line at its own width, and "Who owns what" can be pressed."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

CLEAR = """(() => { const b = document.querySelector('[data-qa=agent-add]').getBoundingClientRect();
  return [...document.querySelectorAll('nav.n-tabs a')].every(a => { const r = a.getBoundingClientRect();
    return r.width > 0 && (r.right <= b.left || r.left >= b.right || r.bottom <= b.top || r.top >= b.bottom); })
    && b.width < 120 && b.right <= innerWidth; })()"""
OWNERS = "nav.n-tabs a[href='/dashboard/board/owners']"


def test_add_covers_no_tab_and_who_owns_what_can_be_pressed() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="agents-add-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        with sqlite3.connect(db) as c:
            c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height, mobile in ((1440, 900, False), (390, 844, True)):
            page.size(width, height, mobile)
            page.goto(base + "/dashboard/agents", 1.0)
            assert page.js(CLEAR), width
            page.click(OWNERS)  # a real press: it fails when anything lies over the tab
            qa.until(page, "location.pathname === '/dashboard/board/owners'", "Who owns what")
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
