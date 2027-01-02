"""CLOUD-MEMBERS (c, d): Ayman adds a cloud chat on the team page, there only with the switch on, and a long name stays in its box."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

import httpx
import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

CHAT = "cloud-builder-" + "x" * 40
NAME = "Cloudengineer" + "y" * 60  # one word: nothing to wrap at
ADD = "[data-qa=cloud-add]"
NAMED = "named-builder"  # a chat with its own name behind that connection, named while it had no right to tasks
PICK = "[data-qa=cloud-form] [name=chat]"
# whatever of a member's box sticks out of it, and a first line (dot, name, model) that broke into two
OUT = """[...document.querySelectorAll('.t-node, .t-map .tt-node')].filter(n => n.offsetWidth).flatMap(n => {
  const box = n.getBoundingClientRect(), row = [...n.querySelector('.row').children].map(e => e.getBoundingClientRect());
  const out = [...n.querySelectorAll('b, .mono-id, .work, .meta')].filter(e => { const r = e.getBoundingClientRect();
    return r.height && (r.right > box.right + 1 || r.bottom > box.bottom + 1); }).map(e => e.className + ':' + e.textContent.slice(0, 20));
  const mid = row.map(r => r.top + r.height / 2);
  return Math.max(...mid) - Math.min(...mid) > 6 ? [...out, 'two lines: ' + n.textContent.trim().slice(0, 30)] : out; })"""


@pytest.mark.parametrize("on", ["1", "0"])
def test_a_cloud_chat_is_added_on_the_team_page(monkeypatch, on: str) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    plain = qa.clean_env
    monkeypatch.setattr(qa, "clean_env", lambda extra: plain({**extra, "HUB_CLOUD_MEMBERS": on}))
    tmp = Path(tempfile.mkdtemp(prefix="cloud-add-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "ad-lead", "--kind", "claude_code")
        qa.hub_cli(tmp, db, "agent", "create", CHAT, "--kind", "claude_app", "--tier", "public")
        subprocess.run(  # noqa: S603
            [sys.executable, "-m", "hub", "persona", "add", NAMED, "--door", CHAT, "--db", str(db)],
            cwd=qa.REPO, env=plain({"PYTHONPATH": str(qa.REPO)}), check=True, capture_output=True, timeout=60,
        )  # fmt: skip
        with sqlite3.connect(db) as c:
            c.execute("UPDATE agents SET scopes=? WHERE id=?", ('["hub:read","hub:send"]', NAMED))
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        team = {
            "id": "ad", "name": "Ad", "host": "mini", "mode": "adopted", "tmux_session": "ad",
            "members": [{"key": "ad-lead", "agent_id": "ad-lead", "role_title": "Lead", "role_key": "lead", "model": "opus", "window": "w"}],
        }  # fmt: skip
        r = httpx.post(f"{base}/v1/teams", json=team, headers={"Authorization": f"Bearer {owner}"})
        assert r.status_code < 300, r.text
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(1280, 900, False)
        page.goto(f"{base}/dashboard/agents/teams/ad", 1.0)
        qa.until(page, "!!document.querySelector('[data-agent=ad-lead]')", "the team")
        if on == "0":
            assert page.js(f"!document.querySelector('{ADD}')")
            assert page.js("fetch(location.pathname + '/cloud').then(r => r.status)") == 404
            return
        page.click(ADD)
        qa.until(page, "!!document.querySelector('[data-qa=cloud-form]')", "the form")
        # nothing is chosen for him, and a press with nothing chosen adds nobody
        assert page.js(f"document.querySelector('{PICK}').value") == ""
        page.click("[data-qa=cloud-save]")
        offers = page.js(
            f"[...document.querySelector('{PICK}').options].slice(1).map(o => o.textContent)"
        )
        assert offers[0] == f"{NAMED} · gets the right to take tasks", offers
        assert offers[-1] == f"{CHAT}: every chat of this connection without a name", offers
        assert "No other chat gets anything" in page.js("document.querySelector('[data-qa=cloud-rights]').textContent")  # fmt: skip
        with sqlite3.connect(db) as c:
            assert (
                c.execute("SELECT COUNT(*) FROM team_members WHERE team_id='ad'").fetchone()[0] == 1
            )
        page.js(f"document.querySelector('{PICK}').value = '{NAMED}'; document.querySelector('[data-qa=cloud-form] [name=name]').value = '{NAME}'; 1")  # fmt: skip
        page.click("[data-qa=cloud-save]")
        qa.until(page, f"!!document.querySelector('[data-agent={NAMED}]')", "the member")
        with sqlite3.connect(db) as c:
            row = c.execute("SELECT cloud_ok, parent_agent_id FROM team_members WHERE agent_id=?", (NAMED,)).fetchone()  # fmt: skip
            runs = c.execute("SELECT COUNT(*) FROM provision_runs WHERE action='edit'").fetchone()[
                0
            ]
            scopes = json.loads(c.execute("SELECT scopes FROM agents WHERE id=?", (NAMED,)).fetchone()[0])  # fmt: skip
        assert tuple(row) == (1, "ad-lead") and runs == 0 and "hub:tasks" in scopes
        for width, height, mobile in ((1280, 900, False), (390, 844, True)):
            page.size(width, height, mobile)
            page.goto(f"{base}/dashboard/agents/teams/ad", 1.5)
            qa.until(page, f"!!document.querySelector('[data-agent={NAMED}]')", "the member")
            if shots:
                page.shot(Path(shots) / f"cloud-{width}.png")
            assert page.js(OUT) == [], (width, page.js(OUT))
            assert page.js("document.documentElement.scrollWidth") <= width
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
