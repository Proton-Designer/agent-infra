"""PLAN-LAST-KNOWN: with no session reporting, the plan card keeps the last reading, muted, and says when it was taken."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from jinja2 import Environment, FileSystemLoader

from hub.console import plan_meter
from tests.console.browser_page import find_browser
from tests.console.test_soft_nav import browser, qa
from tests.delivery.conftest import Hub
from tests.delivery.test_plan import week
from tests.delivery.test_quota import on, usage  # noqa: F401  (a hub with quota-aware delivery on)

pytestmark = pytest.mark.serial  # a real browser

ROOT = Path(__file__).resolve().parents[2]


async def meters(hub, later: timedelta = timedelta()) -> list[dict]:
    """The accounts with a reading; the expected ones without are test_plans_card's."""
    out = await plan_meter.meters(
        hub.db, hub.app.state, ZoneInfo("UTC"), datetime.now(UTC) + later
    )
    return [m for m in out if not m["missing"]]


def draw(plan: list[dict]) -> str:
    env = Environment(loader=FileSystemLoader(ROOT / "hub/dashboard/templates"), autoescape=True)
    return env.get_template("console/_plan_meter.html").render(plan=plan)


@pytest.mark.asyncio
async def test_a_stale_reading_is_still_shown_muted_with_when_it_was_taken(on: Hub):  # noqa: F811
    a, b = [await on.make(x) for x in ("a1", "b1")]
    ends = {"resets_in": 4 * 3600, **week(97, 50)}  # figures that would be amber if they were fresh
    await usage(on, a, 91, age=60, **ends)
    await usage(on, b, 12, age=10, **ends)  # an idle session's lower figure does not speak
    [fresh] = await meters(on)
    html = draw([fresh])
    assert not fresh["stale"] and "pm-fill hot" in html and "plan-projection" in html
    [m] = await meters(on, timedelta(hours=2))
    assert (m["stale"], m["chip"], m["state"], m["ago"]) == (True, "Last known", "UNKNOWN", "2 h")
    assert (m["five"]["used_pct"], m["week"]["used_pct"]) == (91, 97)
    html = draw([m])
    assert html.count('class="pm-fill"') == 2 and "91%" in html and "97%" in html
    assert "hot" not in html and "pm-pace" not in html and "even pace" not in html
    assert "plan-projection" not in html and "unknown" not in html and "updated" not in html
    assert 'class="pm-acct pm-stale"' in html and 'class="pm-chip pm-last"' in html
    assert f'Last reading <time datetime="{m["seen"]}">' in html
    assert "(2 h ago); no session reporting since" in html


@pytest.mark.asyncio
async def test_a_window_that_reset_since_the_reading_has_no_old_figure(on: Hub):  # noqa: F811
    a = await on.make("a1")
    await usage(on, a, 91, resets_in=1800, **week(47, 50))
    [m] = await meters(on, timedelta(hours=1))
    assert m["stale"] and m["five"]["gone"] and not m["week"]["gone"]
    html = draw([m])
    assert "91%" not in html and "47%" in html
    assert f'reset at <time datetime="{m["five"]["resets_at"]}">' in html
    assert html.count("new reading needed") == 1
    [m] = await meters(on, timedelta(days=5))  # the week has gone round too
    html = draw([m])
    assert html.count("new reading needed") == 2 and "47%" not in html
    assert m["chip"] == "Last known" and "(5 d ago)" in html


@pytest.mark.asyncio
async def test_only_a_plan_never_read_is_unknown(on: Hub):  # noqa: F811
    await on.make("a1")
    assert await meters(on) == []
    async with on.db.write() as c:  # a report that carried no figures
        await c.execute(
            "INSERT INTO agent_usage(agent_id,captured_at) VALUES ('a1','2026-01-01T00:00:00.000Z')"
        )
    [m] = await meters(on)
    assert (m["stale"], m["chip"]) == (False, "Unknown")
    assert draw([m]).count("unknown: no fresh reading") == 2


ZONE = "Pacific/Kiritimati"  # UTC+14: the device is nowhere near Central


def viewed(exe, base, token, seen: datetime) -> None:
    local = seen.astimezone(
        ZoneInfo("America/Chicago")
    )  # CONSOLE-TIME-CT: whatever the device says
    clock = f"{local.hour % 12 or 12}:{local:%M} {local:%p} CT"
    said = "document.querySelector('[data-qa=plan-last] time').textContent"
    with browser(exe) as p:
        p.origin = base
        p.size(390, 844, True)
        p.send("Emulation.setTimezoneOverride", timezoneId=ZONE)
        qa.login(p, base, token)
        p.goto(base + "/dashboard", 1.2)
        assert p.js(said).endswith(clock), (p.js(said), clock)
        assert p.js("document.documentElement.scrollWidth <= innerWidth")
        p.js(
            "document.querySelector('.pm').dataset.old = '1'"
        )  # and after the cards are fetched again
        p.js(
            "htmx.ajax('GET', '/dashboard/fragments/home', {target: '#hm-cards-region', select: '#hm-cards', swap: 'innerHTML'})"
        )
        p.pump(1.0)
        assert p.js("!document.querySelector('.pm').dataset.old") and p.js(said).endswith(clock)


@pytest.mark.asyncio
async def test_the_time_of_the_last_reading_is_central_in_a_browser(live):
    exe = find_browser()
    if not exe:
        pytest.skip("no Chromium-family browser installed")
    live.hub.app.state.settings.quota_aware = True
    seen = datetime.now(UTC) - timedelta(hours=2)
    iso = seen.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    ends = (datetime.now(UTC) + timedelta(days=2)).isoformat().replace("+00:00", "Z")
    async with live.hub.db.write() as c:
        await c.execute(
            "INSERT INTO agent_usage(agent_id,five_hour_pct,five_hour_resets_at,seven_day_pct,seven_day_resets_at,captured_at)"
            " VALUES ('ayman',22,?,40,?,?)",
            (ends, ends, iso),
        )
    await asyncio.to_thread(viewed, exe, live.base, live.hub.admin, seen)
