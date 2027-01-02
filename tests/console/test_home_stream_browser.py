"""HOME-STREAM in a real browser: the lanes and the questions are there, a question opens the answer drawer, one press goes back to
the old Home, a phone keeps its Home, and the content policy refuses nothing."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser


def _iso(minutes: int = 0) -> str:
    return (
        (datetime.now(UTC) - timedelta(minutes=minutes))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _seed(db: Path, lanes: int, asks: int) -> None:
    con = sqlite3.connect(db)
    with con:
        con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','on','')")
        con.execute("INSERT INTO rooms(id, kind, created_at) VALUES ('dm-s', 'dm', ?)", (_iso(),))
        for who in ("ayman", "pal"):
            con.execute(
                "INSERT INTO members(room_id, agent_id, joined_at) VALUES ('dm-s', ?, ?)",
                (who, _iso()),
            )
        for i in range(lanes):
            pid = f"P{i}"
            name = (
                f"Project {i} with a rather long name that has to be cut somewhere"
                if i == 1
                else f"Project {i}"
            )
            con.execute(
                "INSERT INTO goals(id, title, status, created_at, updated_at) VALUES (?,?,'active',?,?)",
                (pid, name, _iso(), _iso()),
            )
            con.execute("INSERT INTO project_info(goal_id, updated_at) VALUES (?, '')", (pid,))
            con.execute("INSERT INTO goal_assignees(goal_id, agent_id) VALUES (?, 'pal')", (pid,))
            tid = f"T{i:03}"
            state = "input_required" if i < asks else "working"
            con.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at, data) VALUES (?,'dm-s','ayman','task','b','[]',?,NULL)",
                (tid, _iso()),
            )
            con.execute(
                "INSERT INTO tasks(message_id, state, assignee_id, updated_at, goal_id, title) VALUES (?,?,'pal',?,?,?)",
                (tid, state, _iso(), pid, f"Which colour for thing {i}?"),
            )
            for k, (ago, was, to) in enumerate(
                ((400 - i * 3, "submitted", "working"), (90 + i, "working", "review"))
            ):
                con.execute(
                    "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,'pal','task.stage',?,?)",
                    (f"a{i:03}{k}", _iso(ago), tid, json.dumps({"from": was, "to": to})),
                )
        for i in range(lanes, asks):  # more questions than projects: they stack in their lane
            tid, pid = f"T{i:03}", f"P{i % lanes}"
            con.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at, data) VALUES (?,'dm-s','ayman','task','b','[]',?,NULL)",
                (tid, _iso()),
            )
            con.execute(
                "INSERT INTO tasks(message_id, state, assignee_id, updated_at, goal_id, title) VALUES (?,'input_required','pal',?,?,?)",
                (tid, _iso(), pid, f"Which colour for thing {i}?"),
            )
        con.execute("UPDATE members SET last_read_seq=999999 WHERE agent_id='ayman'")
    con.close()


@pytest.mark.parametrize("lanes, asks", [(8, 3), (24, 0), (3, 1), (40, 40), (3, 9)])
def test_the_stream_home_in_a_browser(lanes: int, asks: int) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="stream-home-")).resolve()
    shots = os.environ.get("STREAM_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        _seed(db, lanes, asks)
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(1280, 900, False)
        page.goto(f"{base}/dashboard/home-next", 2.0)
        if shots:
            page.shot(Path(shots) / f"stream-{lanes}-{asks}.png")
        assert page.js("document.documentElement.scrollWidth") <= 1280
        assert page.js("document.querySelectorAll('#st-over .st-name').length") == lanes
        assert page.js("document.querySelectorAll('#st-over .st-gate').length") == asks
        assert page.js("document.querySelectorAll('#st-over .st-ev').length") == lanes * 2
        said = page.js("document.getElementById('st-say').textContent")
        assert (
            said
            == {
                0: "Everything flows.",
                1: "One thing stands still until you answer.",
                3: "Three things stand still until you answer.",
                9: "Nine things stand still until you answer.",
                40: "40 things stand still until you answer.",
            }[asks]
        )
        # no question covers another, and many of them scroll inside the stream, not down the page
        assert page.js(
            "[...document.querySelectorAll('#st-over .st-gate')].map(g => g.getBoundingClientRect())"
            ".every((a, i, all) => all.every((b, j) => j <= i || a.bottom <= b.top + 1 || b.bottom <= a.top + 1))"
        )
        assert page.js("document.getElementById('st-box').clientHeight") <= 520
        if asks:
            page.click("#st-over .st-gate")
            qa.until(
                page,
                "!document.getElementById('t-drawer').hidden && !!document.querySelector('#t-drawer #hx-close')",
                "the answer drawer",
            )
            page.click("#hx-close")
        page.size(390, 844, True)
        page.goto(f"{base}/dashboard/home-next", 1.0)
        assert page.js(
            "document.getElementById('st-box').offsetParent === null && document.getElementById('st-say').offsetParent === null"
        )
        assert page.js("document.documentElement.scrollWidth") <= 390
        page.size(1280, 900, False)
        page.goto(f"{base}/dashboard/home-next", 1.0)
        page.click("#st-style")  # one press, and the old Home is back
        qa.until(
            page,
            "!document.getElementById('st-box') && !!document.getElementById('st-style')",
            "the old Home",
        )
        assert page.js("document.getElementById('st-style').textContent") == "New Home"
        page.click("#st-style")
        qa.until(page, "!!document.getElementById('st-box')", "the stream again")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)


def test_the_flow_comes_back_after_in_app_navigation(monkeypatch) -> None:
    """Home is left and opened again without a page load: the canvas returns, the loop ends while away, one context for all."""
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    real = sys.modules[qa.start_browser.__module__]
    flags = real.browser_args
    software = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "about:blank"]
    monkeypatch.setattr(real, "browser_args", lambda *a: [f for f in flags(*a)[:-1] if f != "--disable-gpu"] + software)  # fmt: skip
    tmp = Path(tempfile.mkdtemp(prefix="stream-back-")).resolve()
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
        _seed(db, 4, 1)
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        page.size(1280, 900, False)
        page.goto(f"{base}/dashboard", 1.0)
        drawn = "!!document.querySelector('#st-box.gl canvas')"
        if not page.js("!!document.createElement('canvas').getContext('webgl2')"):
            pytest.skip("no software WebGL in this browser")
        qa.until(page, drawn, "the flow")
        page.js("window.__same = 1; window.__first = window.stGl; 1")
        for _ in range(3):
            page.click("a[href='/dashboard/work']")
            qa.until(page, "!document.getElementById('st-box')", "away")
            page.js("window.__frames = 0; var o = window.requestAnimationFrame; window.requestAnimationFrame = f => { window.__frames++; return o.call(window, f); }; 1")  # fmt: skip
            time.sleep(0.5)
            assert page.js("window.__frames") <= 1, "the loop of the screen that was left goes on"
            page.js("window.requestAnimationFrame = o; 1")
            page.click("a[href='/dashboard']")
            qa.until(page, drawn, "the flow again")
        assert page.js("window.__same === 1 && window.stGl === window.__first"), "a page load, or a second context"  # fmt: skip
        assert page.js("window.stGl.shapes.length") == 4
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
