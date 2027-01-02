"""In a low window the foot of the side menu can still be reached: the menu scrolls, nothing in it is cut off."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

# after the menu is scrolled to its end, Sign out lies whole inside the window, and nothing of the menu overlaps the entries above
REACHED = """(() => { const s = document.querySelector('.side'); s.scrollTop = 9999;
  const out = s.querySelector('[hx-post="/dashboard/logout"]').getBoundingClientRect(),
    nav = s.querySelector('.nav').getBoundingClientRect(), foot = s.querySelector('.side-foot').getBoundingClientRect();
  return JSON.stringify({bottom: Math.round(out.bottom), window: innerHeight, clear: foot.top >= nav.bottom - 1}); })()"""


def test_the_foot_of_the_menu_is_reached_in_a_low_window() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="side-menu-")).resolve()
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
        for width, height in ((1440, 560), (1024, 480), (1440, 900)):
            page.size(width, height, False)
            page.goto(base + "/dashboard/channels", 2.0)
            got = json.loads(page.js(REACHED))
            assert got["bottom"] <= got["window"] and got["clear"], (width, height, got)
            # and Chat fits its window: the conversation scrolls, the page does not
            tall = page.js("document.documentElement.scrollHeight")
            assert tall <= height, (width, height, tall)
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
