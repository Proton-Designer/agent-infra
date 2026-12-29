"""HOME-LAYOUT-A: the Home tiles are four pills in the top bar, with the tiles' counts and a sentence each; the plan card moves up."""

from __future__ import annotations

import asyncio
import json
import re
import time
from pathlib import Path

import pytest

from hub.console import home
from tests.console.browser_page import find_browser
from tests.console.conftest import hub, live  # noqa: F401
from tests.console.test_console import login
from tests.console.test_home import owner
from tests.console.test_soft_nav import browser, qa

pytestmark = pytest.mark.serial  # a real browser

ROOT = Path(__file__).resolve().parents[2]


def pill_html(bar: str) -> dict[str, tuple[str, str]]:
    """key -> (value, tooltip) as the page shows them."""
    found = re.findall(
        r'href="[^"]*" aria-describedby="tip-(\w+)" data-qa="pill" data-qa-id="\w+">[^<]*<b id="pill-\w+">([^<]*)</b>.*?'
        r'<span class="tp-tip" role="tooltip" id="tip-\w+">([^<]*)</span>',
        bar,
    )
    return {k: (v, t) for k, v, t in found}


async def test_the_pills_say_what_the_tiles_said(hub):  # noqa: F811
    async with hub.db.write() as c:
        for tid, status in (("one", "running"), ("two", "paused"), ("old", "archived")):
            await c.execute(
                "INSERT INTO teams(id,name,host,status,home_dir,created_at,updated_at) VALUES (?,?,'mini',?,'/tmp/x','t','t')",
                (tid, tid, status),
            )
    c = await login(hub)
    h = await home.build(hub.db, hub.app.state, owner())
    status = await home.svc.status_bar(hub.db, hub.app.state, owner().agent_id)
    t, pills = h["tiles"], {p["key"]: p for p in status["pills"]}
    assert pills["needs"]["value"] == str(t["needs"]["n"]) == str(status["needs"])
    assert pills["teams"]["value"] == f"1/{t['teams']['n']}" == "1/2"
    assert pills["agents"]["value"] == str(t["agents"]["n"])
    assert pills["system"]["value"] == str(t["system"]["n"])
    assert [pills[k]["href"] for k in ("needs", "teams", "agents", "system")] == [
        "/dashboard#needs", t["teams"]["href"], t["agents"]["href"], t["system"]["href"],
    ]  # fmt: skip
    shown = pill_html((await c.get("/dashboard/fragments/statusbar")).text)
    assert {k: v for k, (v, _) in shown.items()} == {k: p["value"] for k, p in pills.items()}
    assert shown["teams"][1].startswith("1 of 2 teams running. Paused and stopped")
    page = (await c.get("/dashboard")).text
    assert "hm-tile" not in page and "Pushes today:" not in page.split("<main", 1)[1]
    assert (
        pill_html(page).keys() == pills.keys()
    )  # in the bar of the page itself, not only after a poll
    other = (await c.get("/dashboard/agents")).text
    assert pill_html(other).keys() == pills.keys()  # every screen
    security = (await c.get("/dashboard/security")).text
    assert (
        'id="system-checks"' in security and "CORE SERVICES" in security
    )  # the System pill lands on the checks


def test_the_sentences():
    rows = [
        {"since": "2026-11-24T00:00:00Z", "age": "6 d"},
        {"since": "2026-11-29T00:00:00Z", "age": "1 d"},
    ]
    teams = [{"status": "running"}, {"status": "stopped"}]

    def say(waiting, running, online, bad, pushes=None, rows=rows):
        t = {
            "needs": {"n": waiting}, "teams": {"n": len(running), "href": "/w"}, "agents": {"n": online, "href": "/a"},
            "system": {"n": bad, "href": "/s"},
        }  # fmt: skip
        return {p["key"]: p for p in home.pills(t, rows, running, 8, pushes)}

    got = say(4, teams, 7, 2, {"pushes": 0, "budget": 8, "quiet": False, "held": 0})
    assert (
        got["needs"]["tip"]
        == "4 things waiting on you: questions, approvals and sign-ups. Oldest: 6 d."
    )
    assert (
        got["teams"]["tip"]
        == "1 of 2 teams running. Paused and stopped teams are not counted as running."
    )
    assert got["agents"]["tip"] == "7 agents online now (seen in the last few minutes)."
    assert got["system"]["tip"] == "2 system checks need a look, 8 healthy. Pushes today: 0 of 8."
    assert [got[k]["warn"] for k in ("needs", "teams", "agents", "system")] == [
        True,
        False,
        False,
        True,
    ]
    none = say(0, [], 1, 0, rows=[])
    assert (
        none["needs"]["tip"] == "Nothing is waiting on you."
        and none["teams"]["tip"] == "No teams yet."
    )
    assert none["agents"]["tip"].startswith("1 agent online")
    assert none["system"]["tip"] == "All systems OK: 8 healthy."
    assert not any(p["warn"] for p in none.values())
    quiet = say(1, teams, 2, 1, {"pushes": 3, "budget": 8, "quiet": True, "held": 2}, rows=[])
    assert quiet["needs"]["tip"] == "1 thing waiting on you: questions, approvals and sign-ups."
    assert (
        quiet["system"]["tip"]
        == "1 system check needs a look, 8 healthy. Pushes today: 3 of 8. Quiet hours on. 2 more held."
    )


SHOWN = "(k => { const t = document.getElementById('tip-' + k), r = t.getBoundingClientRect(); return getComputedStyle(t).display !== 'none' && r.left >= 0 && r.right <= innerWidth + 0.5 && r.height > 0; })('%s')"


def centre(p, sel):
    # on a phone the pills are one sideways-scrolling row: bring the one to be pressed into view first, as a finger would
    p.js(f"document.querySelector('{sel}').scrollIntoView({{block: 'nearest', inline: 'center'}})")
    p.pump(0.1)
    return p.js(
        f"(r => [r.x + r.width / 2, r.y + r.height / 2])(document.querySelector('{sel}').getBoundingClientRect())"
    )


def touch(p, sel, hold=0.0):
    x, y = centre(p, sel)
    p.send("Input.dispatchTouchEvent", type="touchStart", touchPoints=[{"x": x, "y": y}])
    p.pump(hold)
    p.send("Input.dispatchTouchEvent", type="touchEnd", touchPoints=[])
    p.pump(0.4)


def escape(p):
    for kind in ("keyDown", "keyUp"):
        p.send(
            "Input.dispatchKeyEvent",
            type=kind,
            key="Escape",
            code="Escape",
            windowsVirtualKeyCode=27,
        )
    p.pump(0.1)


def mouse(p, kind, x, y):
    extra = {} if kind == "mouseMoved" else {"button": "left", "clickCount": 1}
    p.send("Input.dispatchMouseEvent", type=kind, x=x, y=y, **extra)


def press(p, x, y):
    mouse(p, "mousePressed", x, y)
    mouse(p, "mouseReleased", x, y)
    p.pump(0.1)


def refresh(p):
    """What the bar's 15 s poll does (htmx.trigger(el, "every") does nothing: a check after it proves nothing)."""
    p.js(
        "htmx.ajax('GET', '/dashboard/fragments/statusbar', {target: '#statusbar', swap: 'innerHTML'})"
    )


def visible(p) -> list[str]:
    """The pills whose explanation is on screen now."""
    return p.js(
        "[...document.querySelectorAll('.tp-tip')].filter(t => t.checkVisibility()).map(t => t.id.slice(4))"
    )


def until(p, expr, what, timeout=10.0):
    """Wait for the page to reach the state the next assertion checks (not a fixed pause: a loaded machine is slower)."""
    end = time.monotonic() + timeout
    while not p.js(expr):
        assert time.monotonic() < end, f"timed out waiting for: {what}"
        p.pump(0.05)


def until_visible(p, shown, what=""):
    until(
        p,
        "JSON.stringify([...document.querySelectorAll('.tp-tip')].filter(t => t.checkVisibility()).map(t => t.id.slice(4)))"
        f" === '{json.dumps(shown, separators=(',', ':'))}'",
        f"explanations on screen {shown} {what}",
    )


def hover(p, sel, shown=None):
    x, y = centre(p, sel)
    mouse(p, "mouseMoved", x, y)
    if shown is not None:
        until_visible(p, shown, "after hover")
    else:
        p.pump(0.2)


def drive(exe, base, token):
    def pl(k):
        return f'[data-qa="pill"][data-qa-id="{k}"]'

    def i(k):
        return f'[data-qa="pill-i"][data-qa-id="{k}"]'

    with browser(exe) as p:
        p.origin = base
        # desktop: hover and keyboard focus
        p.size(1440, 900, False)
        qa.login(p, base, token)
        p.goto(base + "/dashboard", 1.2)
        assert not any(p.js(SHOWN % k) for k in ("needs", "teams", "agents", "system"))
        x, y = centre(p, pl("teams"))
        p.send("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        until(p, SHOWN % "teams", "the teams explanation under the pointer")
        assert p.js(SHOWN % "teams")
        p.send("Input.dispatchMouseEvent", type="mouseMoved", x=5, y=600)
        until(p, "!(" + SHOWN % "teams" + ")", "the teams explanation gone when the pointer leaves")
        assert not p.js(SHOWN % "teams")
        p.js(f"document.querySelector('{pl('system')}').focus()")
        assert p.js(SHOWN % "system")
        escape(p)
        assert (
            not p.js(SHOWN % "system") and p.js("document.activeElement.dataset.qaId") == "system"
        )
        p.js("document.activeElement.blur()")
        x, y = centre(p, pl("agents"))  # Escape silenced only what was showing
        p.send("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        until(p, SHOWN % "agents", "the agents explanation under the pointer")
        assert p.js(SHOWN % "agents")
        p.send("Input.dispatchMouseEvent", type="mouseMoved", x=5, y=600)
        p.pump(0.2)
        # the order down the page: greeting and Ask on one row, then the plan, then the latest reply and the lists
        top = "document.querySelector('%s').getBoundingClientRect().top"
        assert abs(p.js(top % "#hm-brief-region") - p.js(top % "#hm-cmd")) < 40
        assert p.js(top % ".hm-top") < p.js(top % ".pm") < p.js(top % ".hm-grid")
        # a reply line, when there is one, sits between the plan and the lists
        p.js(
            """document.getElementById('hm-reply').innerHTML = '<div class="hm-reply"><span class="hm-rtxt">' + 'a long reply '.repeat(40) + '</span></div>'"""
        )
        assert p.js(top % ".pm") < p.js(top % "#hm-reply") < p.js(top % ".hm-grid")
        assert (
            p.js("document.getElementById('hm-reply').getBoundingClientRect().height") < 50
        )  # one line
        assert p.js("!document.querySelector('.hm-tile')")

        # narrow windows with a mouse: the explanation sits below its pill and the click on the pill still goes there
        for width in (700, 390):
            p.size(width, 800, False)
            p.goto(base + "/dashboard", 1.2)
            x, y = centre(p, pl("teams"))
            mouse(p, "mouseMoved", x, y)
            until(p, SHOWN % "teams", f"the teams explanation under the pointer at {width}")
            assert p.js(SHOWN % "teams")
            gap = p.js(
                "document.getElementById('tip-teams').getBoundingClientRect().top"
                f" - document.querySelector('{pl('teams')}').closest('.tp').getBoundingClientRect().bottom"
            )
            assert gap >= 0, (width, gap)
            press(p, x, y)
            p.pump(1.0)
            assert p.js("location.pathname") != "/dashboard", width

        # (i) clicked twice closes: nothing comes back when the pointer leaves, and the bar goes on refreshing
        p.size(1440, 900, False)
        p.goto(base + "/dashboard", 1.2)
        x, y = centre(p, i("needs"))
        mouse(p, "mouseMoved", x, y)
        press(p, x, y)
        assert p.js(SHOWN % "needs")
        press(p, x, y)
        until(p, "!(" + SHOWN % "needs" + ")", "the second click closes the explanation")
        assert not p.js(SHOWN % "needs")
        for where in ("over it", "away"):
            if where == "away":
                mouse(p, "mouseMoved", 5, 600)
                p.pump(0.2)
                assert not p.js(SHOWN % "needs")
            p.js("document.querySelector('#statusbar .pills').dataset.old = '1'")
            refresh(p)
            p.pump(1.0)
            assert p.js("!document.querySelector('#statusbar .pills').dataset.old"), where

        # at most one explanation: what the pointer is on wins over a pill that was clicked, focused or left open
        p.goto(base + "/dashboard", 1.2)
        x, y = centre(p, i("teams"))
        mouse(p, "mouseMoved", x, y)
        press(p, x, y)
        assert visible(p) == ["teams"]
        hover(p, pl("agents"), ["agents"])
        assert visible(p) == ["agents"]
        mouse(p, "mouseMoved", 5, 600)
        until_visible(p, ["teams"], "when the pointer leaves")
        assert visible(p) == ["teams"]  # still open: it comes back alone
        p.js(f"document.querySelector('{pl('system')}').focus()")  # the keyboard moves on
        assert visible(p) == ["system"]
        hover(p, pl("needs"), ["needs"])
        assert visible(p) == ["needs"]
        x, y = centre(p, i("agents"))
        mouse(p, "mouseMoved", x, y)
        press(p, x, y)
        mouse(p, "mouseMoved", 5, 600)
        until_visible(p, ["agents"], "when the pointer leaves")
        assert visible(p) == ["agents"]
        escape(p)
        assert visible(p) == []

        # phone, by touch
        p.size(390, 844, True)
        p.send("Emulation.setTouchEmulationEnabled", enabled=True)
        p.goto(base + "/dashboard", 1.2)
        assert p.js("document.documentElement.scrollWidth <= innerWidth"), (
            "the page scrolls sideways"
        )
        tops = p.js(
            "[...document.querySelectorAll('.pills .tp > .pl')].map(a => Math.round(a.getBoundingClientRect().top))"
        )
        assert len(set(tops)) == 1 and tops[0] > p.js(
            "document.querySelector('.top h1').getBoundingClientRect().top"
        )
        assert p.js(  # the row has the whole width: nothing invisible beside it takes room
            "document.querySelector('.pills').getBoundingClientRect().width"
            " >= document.querySelector('#statusbar').getBoundingClientRect().width - 24"
        )
        touch(p, i("needs"))
        assert p.js(SHOWN % "needs") and p.js("location.pathname") == "/dashboard"
        # the refresh of the bar does not take an open explanation away, and moves nothing
        p.js(
            "window.__shift = 0; new PerformanceObserver(l => l.getEntries().forEach(e => __shift += e.value)).observe({type: 'layout-shift'})"
        )
        p.js("document.querySelector('#statusbar .pills').dataset.old = '1'")
        refresh(p)
        p.pump(1.0)
        assert p.js(SHOWN % "needs") and p.js(
            "!!document.querySelector('#statusbar .pills').dataset.old"
        )
        touch(p, i("needs"))
        assert not p.js(SHOWN % "needs")
        refresh(p)
        p.pump(1.0)
        assert p.js("__shift") < 0.001, p.js("__shift")
        # (i) on one pill, then on another, then a long press on a third: only the last one's
        touch(p, i("needs"))
        touch(p, i("teams"))
        assert visible(p) == ["teams"]
        touch(p, pl("agents"), hold=0.8)
        assert visible(p) == ["agents"]
        p.js(f"document.querySelector('{i('system')}').focus()")  # a keyboard on the phone
        assert visible(p) == ["system"]
        touch(p, pl("needs"), hold=0.8)  # the long press takes the focused one's away
        assert visible(p) == ["needs"]
        escape(p)
        assert visible(p) == []
        # a browser that leaves the focus where it was on a long press (the events only, so nothing moves it): still one
        p.js(f"document.querySelector('{i('system')}').focus()")
        p.js(
            f"document.querySelector('{pl('needs')}').dispatchEvent(new Event('touchstart', {{bubbles: true}}))"
        )
        p.pump(0.8)
        p.js(
            f"document.querySelector('{pl('needs')}').dispatchEvent(new Event('touchend', {{bubbles: true}}))"
        )
        assert visible(p) == ["needs"]
        escape(p)
        assert visible(p) == []
        # a long press explains and does not navigate; a plain tap navigates
        touch(p, pl("agents"), hold=0.8)
        assert p.js(SHOWN % "agents") and p.js("location.pathname") == "/dashboard"
        escape(p)
        assert not p.js(SHOWN % "agents")
        touch(p, pl("agents"))
        p.pump(1.0)
        assert p.js("location.pathname") == "/dashboard/agents"
        assert [x for x in p.problems if not x.startswith("http 404")] == []


async def test_the_explanations_by_hover_focus_and_touch_in_a_browser(live):  # noqa: F811
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    live.hub.app.state.settings.quota_aware = True  # a plan card to place
    async with live.hub.db.write() as c:
        await c.execute(
            "INSERT INTO agent_usage(agent_id,five_hour_pct,five_hour_resets_at,seven_day_pct,seven_day_resets_at,captured_at)"
            " VALUES ('ayman',22,strftime('%Y-%m-%dT%H:%M:%fZ','now','+3 hours'),40,strftime('%Y-%m-%dT%H:%M:%fZ','now','+84 hours'),"
            "strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
        )
    await asyncio.to_thread(drive, exe, live.base, live.hub.admin)
