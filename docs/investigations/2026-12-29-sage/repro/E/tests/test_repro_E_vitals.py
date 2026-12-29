"""Item 18: what the hub says about a laptop that sleeps, and about the Mini. Each test asserts what should hold."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.machines import vitals
from hub.messages import attention
from tests.delivery.conftest import hub  # noqa: F401
from tests.machines.test_vitals import NOW, State, alerts, report, run

pytestmark = pytest.mark.asyncio


async def owner_items(hub):
    return await hub.db.fetchall(
        "SELECT cls, source, subject_key, state FROM attention_items ORDER BY seq"
    )


async def test_a_laptop_asleep_with_hourly_dark_wakes_is_not_an_outage(hub):  # noqa: F811
    """The recorded shape: one report every 61 minutes for a night of 8 hours (21 of the 44 gaps between incidents are under 0.3 min)."""
    for k in range(8):
        wake = NOW + timedelta(minutes=61 * k)
        await report(hub, "macbook", wake)
        for m in range(61):
            await run(hub, wake + timedelta(minutes=m, seconds=30))
    said = [a for a in await alerts(hub) if a.endswith("room-ops")]
    assert said == [], f"{len(said)} lines in #ops for one night's sleep"


async def test_a_sleeping_laptop_does_not_ring_at_half_past_two_at_night(hub, monkeypatch):  # noqa: F811
    """18 Dec 02:29 Central: the first recorded one. Attention is on in production; quiet hours are 23:00-07:00."""
    monkeypatch.setattr(attention, "ON", True)
    at = datetime(2026, 12, 18, 8, 29, tzinfo=UTC)
    await report(hub, "macbook", at - timedelta(minutes=61))
    await run(hub, at)
    got = [tuple(r) for r in await owner_items(hub)]
    assert got  # recorded
    assert not any(cls == "interrupt" and src == "@hub" for cls, src, *_ in got), got


async def test_the_mini_supervisor_dead_while_the_hub_answers_is_told_fast(hub):  # noqa: F811
    """The hub runs on the Mini: a silent Mini supervisor cannot mean the Mini is off or asleep. 10 minutes is generous."""
    await report(hub, "mini", NOW - timedelta(minutes=10))
    await run(hub, NOW)
    assert await alerts(hub) != []


async def test_the_hub_says_that_it_was_away_after_an_outage_of_its_own(hub):  # noqa: F811
    """Mini off for five hours. The hub comes back, the Mini's supervisor reports within the grace time."""
    await report(hub, "mini", NOW - timedelta(hours=5))
    vitals._started = NOW
    await vitals.sweep(hub.db, State(hub.db), NOW + timedelta(seconds=60))  # grace: says nothing
    await report(hub, "mini", NOW + timedelta(seconds=90))
    await vitals.sweep(hub.db, State(hub.db), NOW + timedelta(seconds=240))
    n = await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages WHERE kind='system'")
    assert n["n"] > 0, "a five hour outage of the hub's own machine left no trace"


async def test_the_ops_line_names_the_machine(hub):  # noqa: F811
    await report(hub, "macbook", NOW - timedelta(minutes=62))
    await run(hub, NOW)
    row = await hub.db.fetchone(
        "SELECT body, data FROM messages WHERE room_id='room-ops' AND kind='system'"
    )
    assert "macbook" in (row["body"] + (row["data"] or "")).lower(), row["body"]
