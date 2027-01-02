"""Chat does not move by itself: a reload of an open conversation full of messages shifts the layout by less than 0.02."""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

SHIFT = """window.__cls = 0; window.__moved = [];
var r = x => [Math.round(x.x), Math.round(x.y), Math.round(x.width), Math.round(x.height)].join(',');
new PerformanceObserver(l => { for (const e of l.getEntries()) { window.__cls += e.value;
  window.__moved.push({t: Math.round(e.startTime), v: +e.value.toFixed(3), s: (e.sources || []).map(s => [(s.node && (s.node.id || s.node.className || s.node.nodeName) || '?').toString().slice(0, 30), r(s.previousRect), r(s.currentRect)].join(' '))}); } })
.observe({type: 'layout-shift', buffered: true});"""


def test_a_reload_of_a_full_chat_does_not_move() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="chat-still-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        with sqlite3.connect(db) as c:
            c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
            c.execute(
                "INSERT INTO rooms(id, kind, created_at) VALUES ('dm:ayman:pal', 'dm', '2026-12-01T00:00:00.000Z')"
            )
            for who in ("ayman", "pal"):
                c.execute("INSERT INTO members(room_id, agent_id, joined_at) VALUES ('dm:ayman:pal', ?, '2026-12-01T00:00:00.000Z')", (who,))  # fmt: skip
            for i in range(60):
                body = (
                    f"message {i}: "
                    + "a line of words that has to wrap at least once on a laptop. " * (1 + i % 4)
                    + ("\n\n- one\n- two" if i % 5 == 0 else "")
                )
                c.execute("INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES (?, 'dm:ayman:pal', ?, ?, ?)",
                          (f"m{i:03}", "pal" if i % 3 else "ayman", body, f"2026-12-31T10:{i:02}:00.000Z"))  # fmt: skip
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.send("Page.addScriptToEvaluateOnNewDocument", source=SHIFT)

        def tap(
            said: str,
        ) -> (
            None
        ):  # the newest chat of the phone's list shows at once, not when the 2 s safety net does
            page.size(390, 844, True)
            page.goto(base + "/dashboard/channels?list=1", 1.5)
            page.click(".rl-link")
            page.pump(1.0)
            seen = page.js("(() => { const f = document.getElementById('feed'); return getComputedStyle(f).visibility + ' ' + f.querySelectorAll('li.msg').length; })()")  # fmt: skip
            assert seen.startswith("visible ") and seen != "visible 0", (said, seen)

        tap("many unread")
        page.size(1440, 900, False)
        moved = []
        for _ in range(4):
            page.goto(base + "/dashboard/channels", 2.5)
            moved.append(
                (page.js("+window.__cls.toFixed(3)"), page.js("JSON.stringify(window.__moved)"))
            )
        assert max(v for v, _ in moved) < 0.02, moved
        page.size(390, 844, True)
        page.goto(base + "/dashboard/channels/dm:ayman:pal", 2.5)
        phone = (page.js("+window.__cls.toFixed(3)"), page.js("JSON.stringify(window.__moved)"))
        assert phone[0] < 0.02, phone
        tap("none unread")
        # a message opened from the search does not jump
        page.size(1440, 900, False)
        page.goto(base + "/dashboard/channels/dm:ayman:pal?m=m030", 2.5)
        found = (page.js("+window.__cls.toFixed(3)"), page.js("JSON.stringify(window.__moved)"))
        assert found[0] < 0.02, found
        page.size(390, 844, True)
        page.goto(base + "/dashboard/channels/dm:ayman:pal?m=m030", 2.5)
        found = (page.js("+window.__cls.toFixed(3)"), page.js("JSON.stringify(window.__moved)"))
        assert found[0] < 0.02, found
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
