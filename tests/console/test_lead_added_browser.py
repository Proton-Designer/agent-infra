"""Item 31, in a real browser: a member a team's lead added is listed in Activity, and its Remove button there removes it."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import httpx
import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

LEAD = "kg-lead-1"


def test_remove_in_activity_removes_the_member_a_lead_added() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="lead-added-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"

        def post(token: str, path: str, body: dict) -> None:
            r = httpx.post(base + path, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=30)  # fmt: skip
            assert r.status_code == 201, r.text

        members = [{"key": "lead", "role_title": "Team lead", "role_key": "lead", "model": "opus"}]
        post(owner, "/v1/teams", {"id": "kg", "name": "Kg", "kind": "claude_code", "host": "mini", "home_dir": "/Users/someone/dev/kg", "purpose": "tries the button", "members": members})  # fmt: skip
        # after the team: an id that is taken already would give the lead another one
        lead = qa.hub_cli(
            tmp, db, "agent", "create", LEAD, "--kind", "claude_code", "--machine", "mini"
        )
        post(lead, "/v1/teams/kg/members", {"role_title": "Scribe", "role_key": "engineer", "model": "sonnet", "parent_agent_id": LEAD})  # fmt: skip

        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.goto(f"{base}/dashboard/activity", 1.0)
        row = "document.querySelector('[data-qa=lead-added] .line')"
        assert f"{LEAD} added Scribe" in page.js(f"{row}.textContent")
        page.js(f"{row}.querySelector('button').click(); 1")
        qa.until(
            page, "!!document.querySelector('#t-drawer [data-qa=member-remove-go]')", "the sheet"
        )
        page.click("#t-drawer [data-qa=member-remove-go]")
        qa.until(page, "!document.querySelector('[data-qa=lead-added]') && !!document.querySelector('#feed')", "gone")  # fmt: skip
        con = sqlite3.connect(db)
        left = con.execute("SELECT agent_id FROM team_members WHERE team_id='kg' AND removed_at IS NULL").fetchall()  # fmt: skip
        con.close()
        assert left == [(LEAD,)]
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
