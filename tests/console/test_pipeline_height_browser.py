"""NIGHT-1 item 18: with 60 cards in one column of the Work pipeline the page stays short: the column scrolls inside itself and
its heading stays in view, at a laptop's and at a phone's width."""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

COL = "#loose .t-lboard section.col[data-stage]"
FILL = f"""(() => {{ const list = document.querySelector('{COL} > .cards');
  for (let i = 0; i < 60; i++) {{ const a = document.createElement('article'); a.className = 'lcard'; a.tabIndex = 0;
    a.textContent = 'Card ' + i + ': a title long enough to wrap onto a second line of the column'; list.appendChild(a); }} return 1; }})()"""
SEEN = f"""(() => {{ const c = document.querySelector('{COL}'); c.scrollTop = c.scrollHeight;
  const b = c.getBoundingClientRect(), h = c.querySelector('header').getBoundingClientRect(), last = c.querySelector('.cards > article:last-child').getBoundingClientRect();
  const inner = Array.from(c.querySelectorAll('.cards')).filter(x => x.scrollHeight > x.clientHeight + 1 && getComputedStyle(x).overflowY !== 'visible');
  return JSON.stringify({{tall: b.height, cap: innerHeight * (innerWidth <= 700 ? 0.5 : 0.7) + 1, heading: h.top >= b.top - 1 && h.bottom <= b.bottom,
    lastReached: last.bottom <= b.bottom + 1, inner: inner.length, wide: document.documentElement.scrollWidth > innerWidth + 1}}); }})()"""


def test_a_long_column_scrolls_inside_itself() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="pipe-height-")).resolve()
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
            page.goto(base + "/dashboard/work", 0.5)
            qa.until(page, f"!!document.querySelector('{COL} > .cards')", "the pipeline")
            page.js(FILL)
            seen = json.loads(page.js(SEEN))
            assert seen["tall"] <= min(seen["cap"], 641), (width, seen)
            assert seen["heading"] and seen["lastReached"] and not seen["inner"] and not seen["wide"], (width, seen)  # fmt: skip
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
