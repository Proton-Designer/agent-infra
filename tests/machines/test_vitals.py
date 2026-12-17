"""SELFTEST-SPLIT: a machine silent for an hour is told once, recovered once, never flooded; old and brand-new states stay quiet."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.machines import vitals

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class State:
    def __init__(self, db):
        self.db, self.notifier = db, None


async def report(hub, host: str, at: datetime) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,'{}')"
            " ON CONFLICT(host) DO UPDATE SET last_report_at=excluded.last_report_at",
            (host, iso(at)),
        )


async def alerts(hub) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT json_extract(data,'$.alert') AS a, room_id FROM messages WHERE kind='system' AND json_extract(data,'$.alert') LIKE 'machine_%' ORDER BY seq"
    )
    return [f"{r['a']}@{r['room_id']}" for r in rows]


async def run(hub, at: datetime) -> None:
    vitals._started = at - timedelta(days=1)
    await vitals.sweep(hub.db, State(hub.db), at)


async def test_a_silent_machine_is_told_once_and_recovery_once(hub):
    await report(hub, "macbook", NOW - timedelta(minutes=59))
    await run(hub, NOW)
    assert await alerts(hub) == []  # under an hour: nothing
    await run(hub, NOW + timedelta(minutes=2))
    first = await alerts(hub)
    assert sorted(first) == ["machine_silent@dm:ayman:system", "machine_silent@room-ops"]
    for m in range(1, 200, 7):  # hours of ticks: no flood
        await run(hub, NOW + timedelta(minutes=2 + m))
    assert await alerts(hub) == first
    await report(hub, "macbook", NOW + timedelta(hours=4))
    await run(hub, NOW + timedelta(hours=4, seconds=30))
    after = await alerts(hub)
    assert len(after) == 4 and sum("recovered" in a for a in after) == 2
    await run(hub, NOW + timedelta(hours=4, minutes=2))
    assert await alerts(hub) == after  # once
    # a second incident is a new incident
    await run(hub, NOW + timedelta(hours=6))
    assert len(await alerts(hub)) == 6


async def test_a_machine_that_was_long_gone_before_it_was_seen_is_retired_not_alerted(hub):
    await report(hub, "oldbox", NOW - timedelta(days=9))
    for m in range(0, 600, 60):
        await run(hub, NOW + timedelta(minutes=m))
    assert await alerts(hub) == []


async def test_nothing_is_said_in_the_first_minutes_after_the_hub_starts(hub):
    await report(hub, "macbook", NOW - timedelta(hours=3))
    vitals._started = NOW - timedelta(seconds=30)
    await vitals.sweep(hub.db, State(hub.db), NOW)
    assert await alerts(hub) == []
    await run(hub, NOW)
    assert len(await alerts(hub)) == 2


async def test_a_reporting_machine_says_nothing(hub):
    await report(hub, "mini", NOW - timedelta(seconds=20))
    await run(hub, NOW)
    assert await alerts(hub) == []
