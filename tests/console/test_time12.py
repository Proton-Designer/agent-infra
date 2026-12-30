"""TASK-172: every time the console shows is 12-hour ("1:29 PM CT", CONSOLE-TIME-CT: always Central) with short dates ("Nov 24", "Yesterday")."""

from __future__ import annotations

import os
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hub.config import Settings
from hub.console import home, plan_meter, timefmt
from tests.console.browser_page import find_browser, run_page
from tests.console.test_console import fake_probe, login
from tests.delivery.conftest import add_message

pytestmark = [pytest.mark.asyncio, pytest.mark.serial]  # serial: a real browser
ROOT = Path(__file__).resolve().parents[2] / "hub"


@pytest.fixture
def chicago():
    old = os.environ.get("TZ")
    os.environ["TZ"] = "America/Chicago"
    time.tzset()
    yield
    if old is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old
    time.tzset()


def test_server_formatters_are_12_hour_central(chicago):
    assert timefmt.t12("2026-11-24T19:29:03Z") == "1:29 PM CT"  # CST = UTC-6
    assert timefmt.t12("2026-11-24T06:05:00.000Z") == "12:05 AM CT"
    assert timefmt.t12("2026-11-24T18:00:00Z") == "12:00 PM CT"
    assert timefmt.t12("garbage") == "" and timefmt.t12(None) == ""
    assert (
        timefmt.d12("2020-01-02") == "Jan 2, 2020"
    )  # a bare calendar date never shifts a day with the zone
    assert timefmt.w12("2020-01-02T19:05:00Z") == "Jan 2, 2020, 1:05 PM CT"
    today = timefmt.datetime.now().astimezone().date()
    assert (
        timefmt.day(today) == "Today"
        and timefmt.day(today - timefmt.timedelta(days=1)) == "Yesterday"
    )
    assert timefmt.w12(timefmt.datetime.now().astimezone().isoformat()).endswith(
        ("AM CT", "PM CT")
    ) and "," not in timefmt.w12(timefmt.datetime.now().astimezone().isoformat())


async def test_chat_and_home_render_12_hour_times_server_side(hub, chicago):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    await add_message(hub, "w1", body="hello there")
    c = await login(hub)
    home = (
        await c.get("/dashboard/fragments/home")
    ).text  # the new Home: a date line (loaded as a fragment), no <time> tags
    m = re.search(r'class="hm-date">[^<]*· (\d{1,2}:\d{2} [AP]M CT)<', home)
    assert m, home[:400]
    for path in ("/dashboard/channels/room-general", "/dashboard/activity"):
        page = (await c.get(path)).text
        times = re.findall(r"<time[^>]*>([^<]*)</time>", page)
        assert times, path
        assert 'data-tz="America/Chicago"' in page or "<html" not in page
        assert all(re.fullmatch(r"\d{1,2}:\d{2} [AP]M CT", t) for t in times), (
            path,
            times,
        )  # never 14:05 or 14:05Z


@pytest.mark.parametrize("host", ["America/New_York", "UTC"])
def test_the_zone_is_central_whatever_the_host_says(monkeypatch, host):
    monkeypatch.delenv("HUB_WAKE_TIMEZONE", raising=False)
    monkeypatch.setenv("TZ", host)
    time.tzset()
    try:
        assert timefmt.t12("2026-12-28T18:35:47Z") == "12:35 PM CT"
        assert timefmt.t12("2026-07-15T18:35:00Z") == "1:35 PM CT"  # CDT, UTC-5
        assert timefmt.w12("2020-07-02T04:30:00Z") == "Jul 1, 2020, 11:30 PM CT"
        monkeypatch.setenv("HUB_WAKE_TIMEZONE", "UTC")  # another configured zone says its own name
        assert timefmt.t12("2026-12-28T18:35:47Z") == "6:35 PM UTC"
        monkeypatch.setenv("HUB_WAKE_TIMEZONE", "Nowhere/Nothing")
        assert timefmt.t12("2026-12-28T18:35:47Z") == "12:35 PM CT"
    finally:
        monkeypatch.undo()
        time.tzset()


async def test_with_the_zone_unset_every_side_says_central(hub, monkeypatch):
    """One source: the settings default. Server filters, Home, the plan meter and the zone handed to fmt.js agree."""
    monkeypatch.delenv("HUB_WAKE_TIMEZONE", raising=False)
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    try:
        assert Settings().wake_timezone == "America/Chicago" == timefmt.zone_name()
        assert home._zone(hub.app.state) == ZoneInfo("America/Chicago")
        now = datetime(2026, 12, 28, 18, 35, tzinfo=UTC)
        assert plan_meter._when("2026-12-28T18:35:47Z", home._zone(hub.app.state), now) == (
            "12:35 PM CT"
        )
        hub.app.state.console_probe = fake_probe()
        await hub.make("w1")
        c = await login(hub)
        assert 'data-tz="America/Chicago"' in (await c.get("/dashboard/activity")).text
    finally:
        monkeypatch.undo()
        time.tzset()


def test_the_browser_formatter_stays_in_central_on_a_device_elsewhere(monkeypatch):
    b = find_browser()
    if not b:
        pytest.skip("no Chromium-family browser installed")
    monkeypatch.setenv("TZ", "America/New_York")  # the browser inherits it
    res = run_page(b, Path(__file__).parent / "js" / "fmt_tz_test.html")
    assert res["n"] == 8 and res["fails"] == [], res


@pytest.mark.guard
def test_no_24_hour_time_formatting_is_left_in_the_console_code():
    """A guard: the old display patterns (HH:MM slices, getHours padding, %H:%M for display) must not come back."""
    bad = [
        (r"\[11:16\]", "ISO slice [11:16]"),
        (r"slice\(11, ?16\)", "ISO slice(11,16)"),
        (r"pad\(d\.getHours", "padded 24-hour clock"),
        (r"toLocaleTimeString\(\)", "locale-dependent clock"),
        (r"\.toLocaleString\(\)", "locale-dependent date-time"),
        (r"toLocale(Time|Date)String", "date in the device's zone"),
        (r"\.get(Hours|Minutes|Date|Day|Month|FullYear)\(\)", "date parts in the device's zone"),
    ]
    files = [
        *(ROOT / "dashboard" / "templates").rglob("*.html"),
        *(ROOT / "dashboard" / "static").glob("*.js"),
        *(ROOT / "console").glob("*.py"),
    ]
    hits = []
    for f in files:
        if f.name.endswith(".min.js") or "vendor" in f.parts or f.name == "timefmt.py":
            continue
        text = f.read_text()
        for rx, what in bad:
            if re.search(rx, text):
                hits.append(f"{f.relative_to(ROOT)}: {what}")
    # the console's own formatters (fmt.js, timefmt.py) are the only places that may touch clocks
    assert not hits, hits
