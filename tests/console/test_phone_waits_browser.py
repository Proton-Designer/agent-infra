"""The phone's Home says which closed chat has a message waiting, in the same words as the computer, and asks nothing of him."""

from __future__ import annotations

import json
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
        page.pump(0.5)
        one = "(() => { const b = document.getElementById('ph-waits'); return b.scrollHeight <= b.clientHeight + 1; })()"
        assert page.js(one), "a single row has nothing to scroll"
        assert (
            page.js("document.querySelector('[data-qa=chat-waits-n]').textContent") == "To read 1"
        )
        seen = f"(() => {{ const r = {line}.getBoundingClientRect(); return r.height > 0 && r.left >= 0 && r.right <= innerWidth && r.bottom <= document.getElementById('ph-ask').getBoundingClientRect().top; }})()"  # fmt: skip
        assert page.js(seen), "the line is not in sight"
        assert page.js("document.documentElement.scrollWidth") <= 390
        assert page.js("document.getElementById('ph-say').textContent") == "All clear"
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


# the rows that show, and whether any of them is cut by the edge of the box
ROWS = """(() => { const box = document.getElementById('ph-waits'), b = box.getBoundingClientRect(), all = [...box.querySelectorAll('p')].map(p => p.getBoundingClientRect());
  return JSON.stringify({all: all.length, whole: all.filter(r => r.top >= b.top - 1 && r.bottom <= b.bottom + 1).length,
    cut: all.filter(r => r.top < b.bottom - 1 && r.bottom > b.bottom + 1).length, box: b.bottom <= document.getElementById('ph-ask').getBoundingClientRect().top + 1}); })()"""


@pytest.mark.parametrize("width, height, least", [(390, 844, 6), (360, 640, 3), (320, 568, 2)])
def test_waiting_chats_show_in_whole_rows_with_a_count(width: int, height: int, least: int) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-waits-")).resolve()
    hub = browser = None
    chats = [f"my-chats-{n}" for n in range(8)]
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        for chat in chats:
            qa.hub_cli(tmp, db, "agent", "create", chat, "--kind", "claude_app", "--tier", "public")
        with sqlite3.connect(db) as c:
            c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
            seqs = {}
            for chat in chats:
                c.execute(
                    """UPDATE agents SET scopes='["hub:read","hub:send"]' WHERE id=?""", (chat,)
                )
                room = f"dm:{chat}:pal"
                c.execute("INSERT INTO rooms(id, kind, created_at) VALUES (?, 'dm', ?)", (room, AT))
                for who in ("pal", chat):
                    c.execute(
                        "INSERT INTO members(room_id, agent_id, joined_at) VALUES (?, ?, ?)",
                        (room, who, AT),
                    )
                seqs[chat] = c.execute("INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES (?,?,'pal','hello',?)", (f"m-{chat}", room, AT)).lastrowid  # fmt: skip
        hub, port = qa.start_hub_free(tmp, db)
        with sqlite3.connect(
            db
        ) as c:  # after the start: with the ladder off the hub clears open items as it comes up
            for chat, seq in seqs.items():
                c.execute("INSERT INTO ladder_items(seq, agent_id, sender_id, created_at, rung, fired) VALUES (?, ?, 'pal', ?, 5, '5')", (seq, chat, AT))  # fmt: skip
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(width, height, True)
        page.goto(f"{base}/dashboard/home-next", 2.0)
        qa.until(
            page,
            "document.querySelectorAll('#ph-waits [data-qa=chat-waits]').length === 8",
            "eight lines",
        )
        page.pump(0.5)
        assert (
            page.js("document.querySelector('[data-qa=chat-waits-n]').textContent") == "To read 8"
        )
        said = page.js("document.querySelector('#ph-waits p').textContent")
        assert (
            "has 1 message from pal waiting" in said and "(opens when you open that chat)" in said
        )
        rows = json.loads(page.js(ROWS))
        assert rows["cut"] == 0 and least <= rows["whole"] <= 7 and rows["box"], rows
        # "All clear" itself stays whole above them
        assert page.js(
            "(() => { const c = document.querySelector('#ph-card .clear'); return c.scrollHeight <= c.clientHeight + 1 && c.querySelector('p').getBoundingClientRect().bottom <= c.getBoundingClientRect().bottom; })()"
        )
        # the rest is reached by scrolling the box, and nothing goes sideways
        assert page.js(
            "(() => { const b = document.getElementById('ph-waits'); b.scrollTop = 9999; return b.scrollTop > 0; })()"
        )
        assert page.js("document.documentElement.scrollWidth") <= width
        assert page.js("document.getElementById('ph-say').textContent") == "All clear"
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
