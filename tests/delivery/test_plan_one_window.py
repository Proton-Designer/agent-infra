"""PLAN-NUMBERS 3: Claude may send either plan window alone. It is taken; the missing one is "not reported", never 0 or room to spare."""

from __future__ import annotations

import json
import time
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest

from hub.console import plan_meter, teams_data
from hub.delivery import plan, quota
from tests.delivery.conftest import Hub
from tests.delivery.test_librarian import T0, post_updates
from tests.delivery.test_librarian_gate import check, ready, reasons
from tests.delivery.test_plan import week
from tests.delivery.test_quota import on  # noqa: F401  (a hub with quota-aware delivery on)


async def report(hub, token, *, five=None, seven=None, age=0.0, **extra):
    now = time.time()
    body: dict = {"captured_at": now - age, **extra}
    if five is not None:
        body |= {"five_hour_pct": five, "five_hour_resets_at": now + 3600}
    if seven is not None:
        body |= week(seven, 50)
    return await hub.client.post("/v1/agents/me/usage", headers=hub.h(token), json=body)


async def meter(hub) -> dict:
    return (await plan_meter.meters(hub.db, hub.app.state, ZoneInfo("UTC")))[0]


@pytest.mark.asyncio
async def test_the_week_alone_is_taken_and_the_five_hour_is_not_reported(on: Hub):  # noqa: F811
    a = await on.make("a1")
    assert (await report(on, a, seven=20)).status_code == 200
    got = await plan.usage(on.db)
    assert (got["state"], got["five_hour"], got["not_reported"]) == ("UNKNOWN", None, ["five_hour"])
    assert got["seven_day"] is not None and got["seven_day"]["used_pct"] == 20
    m = await meter(on)
    assert m["chip"] == "No 5-hour figure" and m["no_five"] and not m["no_week"]


@pytest.mark.asyncio
@pytest.mark.parametrize("seven,state", [(95, "EXHAUSTED"), (70, "CONSERVE")])
async def test_the_week_alone_still_says_when_to_hold_back(on: Hub, seven, state):  # noqa: F811
    a = await on.make("a1")
    await report(on, a, seven=seven)
    got = await plan.usage(on.db)
    assert got["state"] == state and got["not_reported"] == ["five_hour"]


@pytest.mark.asyncio
async def test_the_five_hour_alone_is_taken(on: Hub):  # noqa: F811
    a = await on.make("a1")
    assert (await report(on, a, five=30)).status_code == 200
    got = await plan.usage(on.db)
    assert (got["state"], got["seven_day"], got["not_reported"]) == ("NORMAL", None, ["seven_day"])
    m = await meter(on)
    assert m["no_week"] and not m["no_five"]


@pytest.mark.asyncio
async def test_a_reading_with_neither_window_is_refused_and_says_nothing(on: Hub):  # noqa: F811
    a = await on.make("a1")
    assert (await report(on, a)).status_code >= 400
    got = await plan.usage(on.db)
    assert (got["state"], got["not_reported"]) == (
        "UNKNOWN",
        [],
    )  # nothing at all: not "one is missing"


@pytest.mark.asyncio
async def test_a_window_that_disappears_is_gone_and_comes_back(on: Hub):  # noqa: F811
    a = await on.make("a1")
    await report(on, a, five=40, seven=20, age=120)
    await report(
        on, a, seven=21, age=60
    )  # Claude left the 5-hour window out: its old 40 is not kept
    got = await plan.usage(on.db)
    assert (got["five_hour"], got["not_reported"]) == (None, ["five_hour"])
    await report(on, a, five=5, seven=21)
    got = await plan.usage(on.db)
    assert got["five_hour"] is not None and got["five_hour"]["used_pct"] == 5
    assert (got["state"], got["not_reported"]) == ("NORMAL", [])


@pytest.mark.asyncio
async def test_a_hosts_reading_with_the_week_alone_counts(on: Hub):  # noqa: F811
    await on.make("w1")
    await quota.record_host(
        on.db,
        "w1",
        {
            "five_hour_pct": None,
            "five_hour_resets_at": None,
            "captured_at": time.time(),
            **week(91, 50),
        },
    )
    row = await on.db.fetchone("SELECT five_hour_pct AS f, seven_day_pct AS s FROM agent_usage")
    assert row is not None and (row["f"], row["s"]) == (None, 91)


def test_the_teams_page_says_the_pause_cannot_happen():
    usage = dict(teams_data.describe_policies({"usage_monitor": "95"}, no_five_hour=True))["Usage"]
    assert "cannot happen" in usage
    assert (
        "cannot happen" not in dict(teams_data.describe_policies({"usage_monitor": "95"}))["Usage"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("window,named", [("seven_day", "5-hour"), ("five_hour", "weekly")])
async def test_the_librarian_does_not_start_on_a_window_not_reported(
    on: Hub,  # noqa: F811
    tmp_path,
    window,
    named,
):
    gate = await ready(on, tmp_path)
    await post_updates(on, "indexer: 3 created, 0 updated, 0 deleted")
    now = T0 + timedelta(hours=1)
    gate.usage_file.write_text(
        json.dumps(
            {"captured_at": int(now.timestamp()), "rate_limits": {window: {"used_percentage": 1}}}
        )
    )
    await check(on, gate, now)
    assert any(f"{named} quota not reported by Claude" in r for r in reasons(gate)), reasons(gate)
