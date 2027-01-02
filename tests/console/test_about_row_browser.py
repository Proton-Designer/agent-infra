"""Item 26: pressing Change opens the form under its row; Change and Remove stay where they are and as wide as they were."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

BOXES = """(() => { const row = document.querySelector('[data-qa=board-known]');
  return JSON.stringify([...row.querySelectorAll('.b-acts summary, .b-acts button')].map(e => { const r = e.getBoundingClientRect();
    return [Math.round(r.x), Math.round(r.y), Math.round(r.width)]; })); })()"""


def test_change_opens_under_the_row_and_the_buttons_stay() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="about-row-")).resolve()
    hub = browser = None
    at = "2026-12-01T00:00:00.000Z"
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        with sqlite3.connect(db) as c:
            c.execute(
                "INSERT OR REPLACE INTO hub_state(key, value, updated_at) VALUES ('board_mode','on',''), ('facts_mode','on','')"
            )
            c.execute("INSERT INTO fact_subjects(id, name, kind, created_at, created_by) VALUES ('s1','Blue Kite','venture',?,'ayman')", (at,))  # fmt: skip
            c.execute("INSERT INTO facts(id, subject_id, attribute, value, category, kind, source, state, said_by, said_at, created_at)"
                      " VALUES ('f1','s1','stage','first sales','venture','fact','console','current','ayman',?,?)", (at, at))  # fmt: skip
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height, mobile in ((1440, 900, False), (390, 844, True)):
            page.size(width, height, mobile)
            page.goto(base + "/dashboard/board/about", 1.0)
            qa.until(page, "!!document.querySelector('[data-qa=board-known] summary')", "the row")
            page.js("document.querySelector('[data-qa=board-known] summary').scrollIntoView({block: 'center'}); 1")  # fmt: skip
            page.pump(0.3)
            before = page.js(BOXES)
            page.click("[data-qa=board-known] summary")
            page.pump(0.3)
            form = "document.querySelector('[data-qa=board-known] .b-form')"
            assert page.js(BOXES) == before, (width, page.js(BOXES), before)
            assert page.js(f"{form}.getBoundingClientRect().top >= document.querySelector('[data-qa=board-known] summary').getBoundingClientRect().bottom - 1")  # fmt: skip
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
