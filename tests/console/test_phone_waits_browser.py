"""The phone's Home says which closed chat has a message waiting, in the same words as the computer, and asks nothing of him."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

AT = "2026-12-31T10:00:00.000Z"


def test_a_waiting_chat_message_is_said_on_the_phone() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-waits-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        qa.hub_cli(
            tmp, db, "agent", "create", "my-chats", "--kind", "claude_app", "--tier", "public"
        )
        with sqlite3.connect(db) as c:
            c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
            c.execute("""UPDATE agents SET scopes='["hub:read","hub:send"]' WHERE id='my-chats'""")
            c.execute(
                "INSERT INTO rooms(id, kind, created_at) VALUES ('dm:my-chats:pal', 'dm', ?)", (AT,)
            )
            for who in ("pal", "my-chats"):
                c.execute("INSERT INTO members(room_id, agent_id, joined_at) VALUES ('dm:my-chats:pal', ?, ?)", (who, AT))  # fmt: skip
            seq = c.execute("INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES ('m1','dm:my-chats:pal','pal','hello',?)", (AT,)).lastrowid  # fmt: skip
        hub, port = qa.start_hub_free(tmp, db)
        with sqlite3.connect(
            db
        ) as c:  # after the start: with the ladder off the hub clears open items as it comes up
            c.execute("INSERT INTO ladder_items(seq, agent_id, sender_id, created_at, rung, fired) VALUES (?, 'my-chats', 'pal', ?, 5, '5')", (seq, AT))  # fmt: skip
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(390, 844, True)
        page.goto(f"{base}/dashboard/home-next", 2.0)
        line = "document.querySelector('#ph-waits [data-qa=chat-waits]')"
        qa.until(page, f"!!{line}", "the waiting line")
        said = page.js(f"{line}.textContent")
        assert (
            "has 1 message from pal waiting" in said and "(opens when you open that chat)" in said
        )
        seen = f"(() => {{ const r = {line}.getBoundingClientRect(); return r.height > 0 && r.left >= 0 && r.right <= innerWidth && r.bottom <= document.getElementById('ph-ask').getBoundingClientRect().top; }})()"  # fmt: skip
        assert page.js(seen), "the line is not in sight"
        assert page.js("document.documentElement.scrollWidth") <= 390
        assert page.js("document.getElementById('ph-say').textContent") == "All clear"
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
