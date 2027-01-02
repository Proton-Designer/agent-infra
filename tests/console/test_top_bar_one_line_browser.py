"""Item 12: from 1180 to 1920 px the top bar is one line, also while the sign of a running rule stands in it."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

SIGN = """document.querySelector('.mode-host').innerHTML = '<a class="mode-pill"><span class="mode-dot"></span><span class="mode-text">Overnight build · team agent-hub-2 · until 9:00 AM CT · +2</span></a>';
['12','12/14','15','12'].forEach((v, i) => document.querySelectorAll('.pills .tp b')[i].textContent = v); 1"""
ONE = """(() => { const t = document.querySelector('.top').getBoundingClientRect(), all = [...document.querySelectorAll('.pills .tp, .mode-pill, .top-ask, .cmdk')]
  .filter(e => getComputedStyle(e).display !== 'none' && e.getClientRects().length).map(e => e.getBoundingClientRect());
  return t.height <= 72 && all.every(r => r.right <= innerWidth && r.top < t.bottom - 20)
    && new Set([...document.querySelectorAll('.pills .tp')].filter(e => e.getClientRects().length).map(e => Math.round(e.getBoundingClientRect().top))).size === 1; })()"""


def test_the_top_bar_stays_one_line_with_the_sign_of_a_rule() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="bar-line-")).resolve()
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
        for width in (1180, 1280, 1440, 1920):
            page.size(width, 900, False)
            for path in ("/dashboard", "/dashboard/work"):
                page.goto(base + path, 1.2)
                qa.until(page, "!!document.querySelector('.top-ask #hm-cmd') && !!document.querySelector('.pills .tp b')", "the bar")  # fmt: skip
                page.js(SIGN)
                assert page.js(ONE), (width, path, page.js("document.querySelector('.top').getBoundingClientRect().height"))  # fmt: skip
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
