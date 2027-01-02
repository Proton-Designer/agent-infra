"""NEW-HOME in a real browser: the two lists (each item once, both counted), long lists scroll, the ask bar sits in the top bar and
comes back after in-app navigation, the news moves and stands still on hover or with reduced motion, one press goes back to the old
Home, and the content policy refuses nothing."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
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


def _seed(db: Path, lanes: int, asks: int, nobodys: int = 0, news: int = 0) -> None:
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
        for i in range(nobodys):  # a project nobody owns: routing, not a decision
            con.execute(
                "INSERT INTO goals(id, title, status, created_at, updated_at) VALUES (?,?,'active',?,?)",
                (f"N{i}", f"Nobody's thing {i}", _iso(), _iso()),
            )
            con.execute("INSERT INTO project_info(goal_id, updated_at) VALUES (?, '')", (f"N{i}",))
        day = datetime.now(UTC).date().isoformat()
        for i, section in enumerate(["new", "talk", "quiet", "new"][:news]):
            con.execute(
                "INSERT INTO news_items(id, source, kind, title, link, at, seen_at) VALUES (?,'Lab','lab',?,?,?,?)",
                (f"n{i}", f"Title {i}", f"https://lab.example/{i}", _iso(), _iso()),
            )
            con.execute(
                "INSERT INTO news_picks(item_id, day, section, position, line) VALUES (?,?,?,?,?)",
                (
                    f"n{i}",
                    day,
                    section,
                    i,
                    f"Line {i} in {section} with enough words to have a width",
                ),
            )
        con.execute("UPDATE members SET last_read_seq=999999 WHERE agent_id='ayman'")
    con.close()


COUNT = "document.querySelectorAll('[data-qa={}]').length"


def _hub(tmp: Path, **seed: int):
    db = tmp / "hub.db"
    owner = qa.hub_cli(tmp, db, "init")
    qa.hub_cli(tmp, db, "agent", "create", "pal", "--kind", "sdk_worker", "--tier", "local")
    _seed(db, **seed)
    hub, port = qa.start_hub_free(tmp, db)
    return hub, f"http://127.0.0.1:{port}", owner


@pytest.mark.parametrize("asks, nobodys", [(12, 12), (1, 1), (0, 0)])
def test_the_new_home_in_a_browser(asks: int, nobodys: int) -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="home-v3-")).resolve()
    shots = os.environ.get("HOME_SHOTS")
    hub = browser = None
    try:
        hub, base, owner = _hub(tmp, lanes=max(asks, 1), asks=asks, nobodys=nobodys, news=4)
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height in ((1440, 900), (1180, 820), (1920, 1080), (960, 600)):
            page.size(width, height, False)
            page.goto(f"{base}/dashboard", 1.0)
            assert page.js("document.documentElement.scrollWidth") <= width
            # the ask bar is in the top bar, right of Search
            assert page.js(
                "document.querySelector('.top #hm-cmd').getBoundingClientRect().left"
                " >= document.querySelector('.top .cmdk').getBoundingClientRect().right"
            )
            assert page.js(COUNT.format("ny-row")) == asks
            assert page.js(COUNT.format("route-row")) == nobodys
            if shots:
                page.shot(Path(shots) / f"seed-{asks}-{width}.png")
        assert page.js("document.getElementById('nav-needs').textContent") == str(asks + nobodys)
        # the quiet story is not in the moving lines; three picks, two lines, and a copy to loop with
        assert page.js("document.querySelectorAll('.v3-tick').length") == 2
        assert page.js("document.querySelectorAll('.v3-news [id^=ns-]').length") == 4
        for feed in ("Advancements", "Hype", "Quiet signal"):  # the first of each feed
            assert feed in page.js("document.querySelector('.v3-news').textContent")
        moving = "getComputedStyle(document.querySelector('.v3-run')).animationName"
        assert page.js(moving) == "v3-run"
        page.send("Emulation.setEmulatedMedia", features=[{"name": "prefers-reduced-motion", "value": "reduce"}])  # fmt: skip
        assert page.js(moving) == "none"
        page.send("Emulation.setEmulatedMedia", features=[])
        if asks > 7:  # many: each list scrolls in itself
            for box in ("[data-qa=decisions]", "[data-qa=routing] .v3-list"):
                assert page.js(
                    f"(e => e.scrollHeight > e.clientHeight)(document.querySelector('{box}'))"
                )
        if asks:
            page.click("[data-qa=ny-open]")
            qa.until(
                page,
                "!document.getElementById('t-drawer').hidden && !!document.querySelector('#t-drawer #hx-close')",
                "the answer drawer",
            )
            page.click("#hx-close")
        if nobodys == 1:  # "Not needed" takes it off the list, and the count follows
            page.click("[data-qa=route-row] button.n-link")  # a delete asks first
            page.click("[data-qa=route-row] .v3-sure button[type=submit]")
            qa.until(page, COUNT.format("route-row") + " === 0", "the item gone")
            qa.until(page, f"document.getElementById('nav-needs').textContent === '{asks}'", "the count")  # fmt: skip
        if not asks:  # a story of the news becomes a task, and the drawer then leads to it
            news = "document.getElementById('ns-n0').click()"  # the line moves: not by the pointer
            page.js(news)
            qa.until(page, "!!document.getElementById('nw-n0-task')", "the news drawer")
            page.click("#nw-n0-task")
            qa.until(page, "!!document.querySelector('#ntform [name=news]')", "the form")
            title = "document.querySelector('#ntform [name=title]').value"
            assert page.js(title).startswith("Look into: Line 0")
            page.js("document.querySelector('#ntform [name=project]').value = 'none'")
            if shots:
                page.shot(Path(shots) / "news-task.png")
            page.click("#ntform [type=submit]")
            qa.until(page, "!!document.querySelector('.nt-toast')", "said that it was added")
            qa.until(page, "document.getElementById('t-drawer').hidden", "the drawer closed")
            page.js(news)
            qa.until(page, "!!document.querySelector('#nw-n0-task[data-drawer]')", "the way to the task")  # fmt: skip
            if shots:
                page.shot(Path(shots) / "news-made.png")
            page.click("#nw-n0-task")
            qa.until(page, "document.getElementById('t-drawer').textContent.includes('From News')", "the task")  # fmt: skip
            page.goto(f"{base}/dashboard", 1.0)
        # left and opened again without a page load: there is one bar on every page (top-ask), never two and never none
        page.js("window.__same = 1")
        page.click("a[href='/dashboard/work']")
        one = "document.querySelectorAll('.top #hm-cmd .cmp').length === 1 && document.querySelectorAll('#hm-cmd').length === 1"
        qa.until(page, f"location.pathname === '/dashboard/work' && !document.getElementById('v3-say') && {one}", "Work with the bar")  # fmt: skip
        page.click("a[href='/dashboard']")
        qa.until(page, f"!!document.getElementById('v3-say') && {one}", "Home with the bar")
        assert page.js("window.__same") == 1, "a page load"
        page.size(390, 844, True)
        page.goto(f"{base}/dashboard", 1.0)
        assert page.js("document.documentElement.scrollWidth") <= 390
        page.size(1280, 900, False)
        page.goto(f"{base}/dashboard", 1.0)
        assert not page.js("!!document.getElementById('st-style')"), "the switch is not on Home"
        page.goto(f"{base}/dashboard/setup", 1.0)
        page.click("#st-style")  # one press on Settings, and the old Home is back
        qa.until(page, "!!document.querySelector('[data-qa=home-switch]') && document.getElementById('st-style').textContent.includes('new')", "the switch turned")  # fmt: skip
        page.goto(f"{base}/dashboard", 1.0)
        qa.until(page, "!!document.getElementById('h-map') && !document.querySelector('.top #hm-cmd')", "the old Home")  # fmt: skip
        page.click("#st-style")
        qa.until(page, "!!document.querySelector('[data-qa=routing]')", "the new Home again")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
