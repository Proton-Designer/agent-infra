"""TEAM-ACCOUNT: the New team form in a real browser, at laptop and phone width: the account that is picked is the one that is said
before Create and the one the team gets."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

PICK = "#wiz input[name=pol_claude_account][value=claude-b]"


def test_the_picked_account_is_the_one_the_team_gets() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="team-account-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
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
        for width, height, mobile in ((1280, 900, False), (390, 844, True)):
            slug = f"acc-{width}"
            page.size(width, height, mobile)
            page.goto(f"{base}/dashboard/agents", 1.0)
            page.js("document.querySelector('[data-qa=team-new]').click(); 1")
            qa.until(page, "!!document.querySelector('#wiz[data-init]')", "the form")
            page.js(f"var n = document.querySelector('#wiz input[name=name]'); n.value = '{slug}'; n.dispatchEvent(new Event('input', {{bubbles: true}})); 1")  # fmt: skip
            page.js("var p = document.querySelector('#wiz [name=purpose]'); p.value = 'tries the second account'; p.dispatchEvent(new Event('input', {bubbles: true})); 1")  # fmt: skip
            page.click("#wiz [data-next]")
            qa.until(page, f"document.querySelector('{PICK}').offsetParent !== null", "the choice")
            assert page.js("document.querySelector('#wiz input[name=pol_claude_account]').checked")
            page.click(PICK)
            if shots:
                page.shot(Path(shots) / f"account-{width}.png")
            assert page.js("document.documentElement.scrollWidth") <= width
            for _ in range(3):
                page.click("#wiz [data-next]")
            qa.until(page, "document.querySelector('#review').offsetParent !== null", "the review")
            assert "Claude accountPlan 2" in page.js("document.querySelector('#review').textContent")  # fmt: skip
            page.click("#wiz [data-create]")
            qa.until(page, "!!document.querySelector('[data-run]')", "created")
            con = sqlite3.connect(db)
            row = con.execute("SELECT policies FROM teams WHERE id=?", (slug,)).fetchone()
            con.close()
            assert json.loads(row[0])["claude_account"] == "claude-b"
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
