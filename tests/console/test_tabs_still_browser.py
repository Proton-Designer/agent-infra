"""NIGHT-1 item 7: a tab switch in Settings moves nothing. On a phone the tab strip is wider than the screen: it stays where he
swiped it to, so the tab under his finger does not jump away when the next screen is drawn."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

TABS = [
    "/dashboard/board/settings",
    "/dashboard/rules",
    "/dashboard/security",
    "/dashboard/setup",
    "/dashboard/board/about",
]
AT = """(function () {
  var f = function (s) { var r = document.querySelector(s).getBoundingClientRect(); return [Math.round(r.left), Math.round(r.top)]; };
  var strip = document.querySelector('nav.n-tabs'), w = Math.round(strip.getBoundingClientRect().width);
  return JSON.stringify([location.pathname, f('h1'), f('nav.n-tabs'), f('nav.n-tabs a'), w]);
})()"""


COVERED = """(function () {
  var b = document.querySelector('.n-bell'); if (!b) return false; var r = b.getBoundingClientRect();
  return [...document.querySelectorAll('nav.n-tabs a')].some(function (a) {
    var s = a.closest('nav').getBoundingClientRect(), q = a.getBoundingClientRect(), left = Math.max(q.left, s.left), right = Math.min(q.right, s.right);
    return left < right && left < r.right && r.left < right && q.top < r.bottom && r.top < q.bottom;
  });
})()"""


def test_no_tab_switch_moves_the_heading_or_the_tabs() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="tabs-still-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        con = sqlite3.connect(db)  # the six-entry menu: the five tabs stand under Settings
        con.execute("INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('board_mode', 'on', '2026-01-01T00:00:00Z')")  # fmt: skip
        con.commit()
        con.close()
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height, mobile in ((1280, 800, False), (390, 844, True)):
            page.size(width, height, mobile)
            for start in TABS:
                for to in TABS:
                    if start == to:
                        continue
                    page.goto(base + start, 0.3)
                    qa.until(page, "!!document.querySelector('nav.n-tabs a.on')", start)
                    link = f"nav.n-tabs a[href='{to}']"
                    # he swipes the strip until the tab he wants is in sight, as far as that takes and no further
                    page.js(f"document.querySelector(\"{link}\").scrollIntoView({{block: 'nearest', inline: 'nearest'}}); 1")  # fmt: skip
                    before = page.js(AT)
                    assert not page.js(COVERED), (
                        width,
                        start,
                        "the Alerts button lies over the tabs",
                    )
                    page.js(f'document.querySelector("{link}").click(); 1')
                    qa.until(page, f"location.pathname === '{to}' && !!document.querySelector(\"{link}.on\")", to)  # fmt: skip
                    qa.until(page, "!document.querySelector('main.page').hasAttribute('hx-disable')", "drawn")  # fmt: skip
                    after = page.js(AT)
                    assert after.replace(to, start) == before, (width, start, to, before, after)
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
