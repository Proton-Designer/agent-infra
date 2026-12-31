"""NEW-TEAM (item 31): the New team form in a real browser, at laptop and phone width: the first page alone makes a team, with its first
job; it asks for a purpose; the other pages stay reachable."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser


def test_the_first_page_alone_makes_a_team_with_its_first_job() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="new-team-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub = browser = None

    def shown(sel: str) -> str:
        return f"document.querySelector('#wiz {sel}').offsetParent !== null"

    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def put(name: str, text: str) -> None:
            page.js(f"var n = document.querySelector('#wiz [name={name}]'); n.value = '{text}'; n.dispatchEvent(new Event('input', {{bubbles: true}})); 1")  # fmt: skip

        def off(sel: str) -> bool:
            return bool(page.js(f"document.querySelector('#wiz {sel}').disabled"))

        for width, height, mobile in ((1280, 900, False), (390, 844, True)):
            slug = f"quick-{width}"
            page.size(width, height, mobile)
            page.goto(f"{base}/dashboard/agents", 1.0)
            page.js("document.querySelector('[data-qa=team-new]').click(); 1")
            qa.until(page, "!!document.querySelector('#wiz[data-init]')", "the form")
            assert page.js(shown("[data-create]")) and off("[data-create]")
            put("name", slug)
            assert not off("[data-next]")  # the details can be looked at before the rest is typed
            assert off("[data-create]") and "what the team is for" in page.js("document.querySelector('#need').textContent")  # fmt: skip
            put("purpose", "keeps the quick form honest")
            assert not off("[data-create]") and not page.js(shown("[data-first-done]"))
            put("first_job", "Read the plan and list what is missing")
            assert page.js(shown("[data-first-done]")) and not off("[data-create]")
            put("first_done", "")
            assert off("[data-create]")  # a job without an end is not a job
            put("first_done", "The list is on the board")
            quick = page.js("document.querySelector('#wiz [data-quick]').textContent")
            assert "3 agents (1 Opus, 2 Sonnet)" in quick and f"~/dev/{slug}" in quick, quick
            assert page.js("document.documentElement.scrollWidth") <= width
            if shots:
                page.shot(Path(shots) / f"new-team-{width}.png")
            # the other pages are one press away, and back again keeps what was typed
            page.click("#wiz [data-next]")
            qa.until(page, shown("[name=color]"), "the second page")
            assert not page.js(shown("[data-create]"))
            page.click("#wiz [data-back]")
            qa.until(page, shown("[data-quick]"), "the first page")
            page.click("#wiz [data-create]")
            qa.until(page, "!!document.querySelector('[data-run]')", "created")
            con = sqlite3.connect(db)
            goal = con.execute("SELECT title, definition_of_done FROM goals WHERE team_id=?", (slug,)).fetchone()  # fmt: skip
            team = con.execute("SELECT purpose FROM teams WHERE id=?", (slug,)).fetchone()
            con.close()
            assert goal == ("Read the plan and list what is missing", "The list is on the board")
            assert team == ("keeps the quick form honest",)
            # a failed creation: Retry asks the host again and says so at the button
            con = sqlite3.connect(db, timeout=20)
            con.execute("UPDATE teams SET status='failed' WHERE id=?", (slug,))
            con.execute("UPDATE provision_runs SET state='failed' WHERE team_id=?", (slug,))
            con.commit()
            page.js("document.querySelector('#prog-retry').hidden = false; 1")
            page.click("#prog-retry")
            said = "document.querySelector('#prog-err').textContent"
            qa.until(page, f"{said}.includes('being started again')", "the answer")
            assert page.js("document.querySelector('#prog-open').offsetParent !== null")
            runs = con.execute("SELECT COUNT(*) FROM provision_runs WHERE team_id=? AND action='start' AND state='requested'", (slug,)).fetchone()  # fmt: skip
            con.close()
            assert runs == (1,)
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
