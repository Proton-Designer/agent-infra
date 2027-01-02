"""Item 3 in a real browser, laptop and phone: "Jump to latest" stays under a real press (button held, then let go; a touch tap),
and "Not sent" is in the chat list on the phone and after a reload."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa
from tests.console.test_chat_more_browser import BOX, FEED, _fill

pytestmark = pytest.mark.serial  # a real browser

AT_END = f"{FEED}.scrollHeight - {FEED}.scrollTop - {FEED}.clientHeight < 80"
JUMP = "document.querySelector('.jump')"
NEWEST = f"!!{FEED} && !{FEED}.hasAttribute('data-past') && {AT_END}"
HELD = 0.35  # seconds a finger or the mouse button stays down: long enough for the pressed look


def test_a_real_press_on_jump_to_latest_and_the_unsent_mark() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="chat-press-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub: Any = None
    browser: Any = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        con = sqlite3.connect(db)
        rooms = {a: "dm:" + ":".join(sorted(("ayman", a))) for a in ("pal", "sam")}
        for a in rooms:
            qa.hub_cli(tmp, db, "agent", "create", a, "--kind", "sdk_worker", "--tier", "local")
        with con:
            for a, r in rooms.items():
                con.execute("INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?, NULL, 'dm', 'ayman', '2026-01-01T00:00:00.000Z', 'all', 'admins')", (r,))  # fmt: skip
                for m in ("ayman", a):
                    con.execute("INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')", (r, m))  # fmt: skip
        con.close()
        for a, r in rooms.items():
            _fill(db, r, a)
        con = sqlite3.connect(db)
        old = con.execute("SELECT id FROM messages WHERE room_id=? AND body LIKE '%#20'", (rooms["pal"],)).fetchone()[0]  # fmt: skip
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)

        def wait(expr: str, what: str) -> None:
            qa.until(page, expr, what)

        def up_and_wait_for_the_button() -> tuple[float, float]:
            """At an old message the button shows; a point in its LEFT half."""
            page.goto(f"{base}/dashboard/channels/{rooms['pal']}?m={old}", 1.0)
            wait(f"{FEED}.checkVisibility() && {FEED}.hasAttribute('data-past')", "the old message")
            wait(f"!{JUMP}.hidden && {JUMP}.getClientRects().length > 0", "the button")
            time.sleep(0.3)
            box = page.js(f"(() => {{ const r = {JUMP}.getBoundingClientRect(); return [r.left + r.width * 0.25, r.top + r.height / 2]; }})()")  # fmt: skip
            return box[0], box[1]

        def under(x: float, y: float) -> bool:
            return bool(page.js(f"document.elementFromPoint({x}, {y}) === {JUMP}"))

        for width, height, mobile in ((1280, 900, False), (390, 844, True)):
            page.size(width, height, mobile)
            page.send("Emulation.setTouchEmulationEnabled", enabled=mobile, maxTouchPoints=5)
            page.goto(f"{base}/dashboard/channels/{rooms['pal']}", 1.0)
            wait(f"{FEED}.checkVisibility() && {AT_END}", "the chat at its end")

            # the mouse button goes down, stays, comes up
            x, y = up_and_wait_for_the_button()
            page.send("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
            page.send("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)  # fmt: skip
            time.sleep(HELD)
            stayed = under(x, y)
            page.send("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)  # fmt: skip
            assert stayed, f"{width}: the pressed button moved away"
            wait(NEWEST, "the newest, by mouse")

            if mobile:  # a finger
                x, y = up_and_wait_for_the_button()
                page.send("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])  # fmt: skip
                time.sleep(HELD)
                stayed = under(x, y)
                page.send("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
                assert stayed, f"{width}: the touched button moved away"
                wait(NEWEST, "the newest, by a tap")

            # half a message, then the list: on the phone the list covers the chat, and the chat stays the chosen one
            half = f"not yet {width}"
            mark = f"(document.querySelector('.crow[data-id=\"{rooms['pal']}\"] .cdraft') || {{textContent: ''}}).textContent"
            page.js(f"{BOX}.focus()")
            page.send("Input.insertText", text=half)
            if mobile:
                page.js("document.querySelector('[data-cp-back]').click(); 1")
                wait(f"{mark}.includes('{half}')", "the mark in the phone's list")
            for way in (rooms["pal"], ""):  # a reload on the chat, and on the list's own address
                page.goto(f"{base}/dashboard/channels/{way}".rstrip("/"), 1.0)
                wait(f"{mark}.includes('{half}')", "the mark after a reload")
            if shots:
                page.shot(Path(shots) / f"chat-press-{width}.png")
            # sent: the mark goes with the draft
            page.goto(f"{base}/dashboard/channels/{rooms['pal']}", 1.0)
            wait(f"({BOX} || {{value: ''}}).value === '{half}'", "the draft back in the box")
            page.click("#post-form .cmp-send")
            wait(f"{mark} === ''", "no mark once it is sent")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
