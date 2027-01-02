"""Item 12: what the live map is told (names, states, counts; no words), and the map in a real browser, laptop and phone."""

from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.console.map_router import live_map
from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa
from tests.console.test_console import client
from tests.console.test_home_next import c  # noqa: F401
from tests.scratch.conftest import pad  # noqa: F401  a team "build" with a lead, and an agent of its own

pytestmark = pytest.mark.serial  # a real browser

URL = "/dashboard/home-next/map.json"


async def test_names_states_and_counts_and_no_words(pad):  # noqa: F811
    now = datetime.now(UTC)
    at = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    old = (now - timedelta(hours=1)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    async with pad.db.write() as w:
        for n, (who, when) in enumerate((("ayman", at), ("ayman", at), ("ayman", old), ("build-lead", at))):  # fmt: skip
            await w.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,'r-build',?,'text','a secret word',?)",
                (f"m{n}", who, when),
            )
    got = await live_map(pad.db, now)
    [team] = got["teams"]
    assert (team["name"], [m["id"] for m in team["members"]]) == ("Build", ["build-lead"])
    # his two messages went to the team; what its own lead said in its room went nowhere else
    assert got["ways"] == [{"from": "hub", "to": "team:build", "n": 2}] and got["messages"] == 2
    assert "secret" not in str(got)


async def test_only_his_session(hub, c):  # noqa: F811
    assert (await c.get(URL)).status_code == 200
    assert (await client(hub.app).get(URL)).status_code in (401, 403)


def _first_tap_names_the_next_opens(page, base: str) -> None:
    """A finger cannot hover: a tap says who it is and stays on Home, a tap on that name opens it."""
    tip = "document.querySelector('.h-maptip')"
    page.send("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=5)
    left, top, w, h = page.js("(() => { const r = document.querySelector('#h-map canvas').getBoundingClientRect(); return [r.left, r.top, r.width, r.height]; })()")  # fmt: skip
    for i in range(400):  # across the middle, where the teams go round
        x, y = left + 30 + (i * 37) % (w - 60), top + h * 0.42 + (i * 11) % (h * 0.3)
        page.send("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])
        page.send("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
        # looked at from here, for a while: a slow machine draws late, and a second tap on the same one would open its page
        shown = False
        for _ in range(8):
            time.sleep(0.05)
            if shown := page.js(f"!{tip}.hidden"):
                break
        if shown:
            break
    said = page.js(f"{tip}.textContent")
    assert said.endswith(" · Open") and page.js("location.pathname") == "/dashboard/home-next", said
    box = page.js(f"(() => {{ const r = {tip}.getBoundingClientRect(); return [r.left, r.right, r.height]; }})()")  # fmt: skip
    assert box[0] >= left and box[1] <= left + w and box[2] >= 43.5, box
    if shots := os.environ.get("BOARD_SHOTS"):
        page.shot(Path(shots) / "map-390-tapped.png")
    page.click(".h-maptip")
    qa.until(page, "/^\\/dashboard\\/(agents\\/teams|dm)\\//.test(location.pathname)", "its page")
    page.send("Emulation.setTouchEmulationEnabled", enabled=False)
    page.goto(f"{base}/dashboard/home-next", 1.0)


def test_the_map_in_a_browser() -> None:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="map-")).resolve()
    shots = os.environ.get("BOARD_SHOTS")
    hub = browser = None
    try:
        db = tmp / "hub.db"
        owner = qa.hub_cli(tmp, db, "init")
        names = ["alfred", "malachi", "sage", "jarvis", "librarian", "spectre", *(f"eng{n}" for n in range(9))]  # fmt: skip
        for name in names:
            qa.hub_cli(tmp, db, "agent", "create", name, "--kind", "sdk_worker", "--tier", "local")
        at = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        con = sqlite3.connect(db)
        with con:
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','shadow','')")  # fmt: skip
            # the phone page from before the four screens stays behind its switch: this test is of that page
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('home_phone','old','')")  # fmt: skip
            # the map stands on the old Home only; the new one has none
            con.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('home_style','old','')")  # fmt: skip
            for i, name in enumerate(("Agent Hub", "Agent Hub 2", "Tenure")):
                con.execute("INSERT INTO rooms(id, name, kind, created_by, created_at) VALUES (?,?,'group','ayman',?)", (f"r{i}", f"team-{i}", at))  # fmt: skip
                con.execute("INSERT INTO teams(id, name, host, status, room_id, home_dir, created_at, updated_at) VALUES (?,?,'mini',?,?,'/tmp/x',?,?)", (f"t{i}", name, "running" if i < 2 else "stopped", f"r{i}", at, at))  # fmt: skip
                for k in range(3):
                    con.execute("INSERT INTO team_members(team_id, agent_id, role_title, role_key, model, position, added_at) VALUES (?,?,'Engineer','engineer','sonnet',?,?)", (f"t{i}", f"eng{i * 3 + k}", k, at))  # fmt: skip
                    con.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,'ayman','text','x',?)", (f"m{i}{k}", f"r{i}", at))  # fmt: skip
            columns = {r[1] for r in con.execute("PRAGMA table_info(presence)")}
            for name in names:
                row = {"agent_id": name, "status": "idle", "heartbeat_at": at, "updated_at": at}
                row = {k: v for k, v in row.items() if k in columns}
                con.execute(f"INSERT OR REPLACE INTO presence({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))  # noqa: S608  # fmt: skip
        con.close()
        hub, port = qa.start_hub_free(tmp, db)
        base = f"http://127.0.0.1:{port}"
        browser = qa.start_browser(exe, tmp, 0)
        page = qa.Page(qa.browser_port(tmp, browser))
        page.origin = base
        qa.login(page, base, owner)
        for width, height, mobile in ((1280, 900, False), (390, 844, True)):
            page.size(width, height, mobile)
            for theme in ("dark", "light"):
                page.js(f"localStorage.setItem('os-theme', '{theme}'); 1")
                page.goto(
                    f"{base}/dashboard/{'home-next' if mobile else 'agents'}", 1.0
                )  # HOME-STREAM moved it there
                qa.until(page, "document.querySelectorAll('.h-maplist a').length >= 3", "the teams")
                # something is drawn, and it moves
                sum_ = "(() => { const c = document.querySelector('#h-map canvas'), d = c.getContext('2d').getImageData(0, 0, c.width, c.height).data; let s = 0; for (let i = 3; i < d.length; i += 41 * 4) s += d[i]; return s })()"
                first = page.js(sum_)
                assert first > 0
                qa.until(page, f"{sum_} !== {first}", "it moves")
                assert page.js("document.documentElement.scrollWidth") <= width
                if shots:
                    page.shot(Path(shots) / f"map-{width}-{theme}.png")
            if mobile:
                _first_tap_names_the_next_opens(page, base)
            page.click("#h-mapbtn")
            qa.until(page, "document.getElementById('h-map').classList.contains('off')", "hidden")
            page.goto(f"{base}/dashboard/{'home-next' if mobile else 'agents'}", 1.0)
            assert page.js("document.getElementById('h-map').classList.contains('off')")
            if mobile:  # on Home the command bar stays under the hidden map
                assert page.js("document.querySelector('.h-hello form').getBoundingClientRect().width") > 200  # fmt: skip
            page.click("#h-mapbtn")
        assert not page.problems, page.problems
    finally:
        qa.stop(browser)
        qa.stop(hub)
        shutil.rmtree(tmp, ignore_errors=True)
