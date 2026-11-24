"""TASK-172: every time the console shows is 12-hour local ("1:29 PM") with short dates ("Nov 24", "Yesterday")."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path

import pytest

from hub.console import timefmt
from tests.console.test_console import fake_probe, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio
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


def test_server_formatters_are_12_hour_local(chicago):
    assert timefmt.t12("2026-11-24T19:29:03Z") == "1:29 PM"  # CST = UTC-6
    assert timefmt.t12("2026-11-24T06:05:00.000Z") == "12:05 AM"
    assert timefmt.t12("2026-11-24T18:00:00Z") == "12:00 PM"
    assert timefmt.t12("garbage") == "" and timefmt.t12(None) == ""
    assert (
        timefmt.d12("2020-01-02") == "Jan 2, 2020"
    )  # a bare calendar date never shifts a day with the zone
    assert timefmt.w12("2020-01-02T19:05:00Z") == "Jan 2, 2020, 1:05 PM"
    today = timefmt.datetime.now().astimezone().date()
    assert (
        timefmt.day(today) == "Today"
        and timefmt.day(today - timefmt.timedelta(days=1)) == "Yesterday"
    )
    assert timefmt.w12(timefmt.datetime.now().astimezone().isoformat()).endswith(
        ("AM", "PM")
    ) and "," not in timefmt.w12(timefmt.datetime.now().astimezone().isoformat())


async def test_chat_and_home_render_12_hour_times_server_side(hub, chicago):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    await add_message(hub, "w1", body="hello there")
    c = await login(hub)
    home = (
        await c.get("/dashboard/fragments/home")
    ).text  # the new Home: a date line (loaded as a fragment), no <time> tags
    m = re.search(r'class="hm-date">[^<]*· (\d{1,2}:\d{2} [AP]M)<', home)
    assert m, home[:400]
    for path in ("/dashboard/channels/room-general", "/dashboard/activity"):
        page = (await c.get(path)).text
        times = re.findall(r"<time[^>]*>([^<]*)</time>", page)
        assert times, path
        assert all(re.fullmatch(r"\d{1,2}:\d{2} [AP]M", t) for t in times), (
            path,
            times,
        )  # never 14:05 or 14:05Z


def test_no_24_hour_time_formatting_is_left_in_the_console_code():
    """A guard: the old display patterns (HH:MM slices, getHours padding, %H:%M for display) must not come back."""
    bad = [
        (r"\[11:16\]", "ISO slice [11:16]"),
        (r"slice\(11, ?16\)", "ISO slice(11,16)"),
        (r"pad\(d\.getHours", "padded 24-hour clock"),
        (r"toLocaleTimeString\(\)", "locale-dependent clock"),
        (r"\.toLocaleString\(\)", "locale-dependent date-time"),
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
