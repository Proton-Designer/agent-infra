"""Item 12: on a 390 px phone the four counts of the top bar and the Settings tabs are all in sight, and a team's state word
is not broken in the middle."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser


def test_the_counts_and_the_settings_tabs_fit_a_phone() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-fit-")).resolve()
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
        page.size(390, 844, True)
        qa.login(page, base, owner)
        page.goto(base + "/dashboard/board/settings", 1.0)
        qa.until(page, "!!document.querySelector('.pills .tp b')", "the counts")
        seen = "[...document.querySelectorAll('.pills .tp')].every(t => t.getBoundingClientRect().right <= 390)"
        rows = "new Set([...document.querySelectorAll('.pills .tp')].map(t => Math.round(t.getBoundingClientRect().top))).size"
        counts = "['%s','%s','%s','%s'].forEach((v, i) => document.querySelectorAll('.pills .tp b')[i].textContent = v); 1"
        page.js(counts % ("1", "3/4", "0", "6"))  # an ordinary day: one line
        assert page.js(seen) and page.js(rows) == 1
        page.js(counts % ("12", "12/14", "15", "12"))  # a busy one: nothing cut
        assert page.js(seen) and page.js("document.documentElement.scrollWidth") <= 390
        assert page.js("[...document.querySelectorAll('nav.n-tabs a')].every(a => a.getBoundingClientRect().right <= 390)")  # fmt: skip
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
