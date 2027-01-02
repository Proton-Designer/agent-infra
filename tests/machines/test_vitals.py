"""SELFTEST-SPLIT: an always-on machine silent for 5 minutes is told once, recovered once, never flooded; old and brand-new states stay quiet."""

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
    await report(hub, "mini", NOW - timedelta(minutes=4))
    await run(hub, NOW)
    assert await alerts(hub) == []  # under five minutes: nothing
    await run(hub, NOW + timedelta(minutes=2))
    first = await alerts(hub)
    assert sorted(first) == ["machine_silent@dm:ayman:system", "machine_silent@room-ops"]
    for m in range(1, 200, 7):  # hours of ticks: no flood
        await run(hub, NOW + timedelta(minutes=2 + m))
    assert await alerts(hub) == first
    await report(hub, "mini", NOW + timedelta(hours=4))
    await run(hub, NOW + timedelta(hours=4, seconds=30))
    assert await alerts(hub) == first  # the all-clear waits until it has lasted for 15 minutes
    await report(hub, "mini", NOW + timedelta(hours=4, minutes=15))
    await run(hub, NOW + timedelta(hours=4, minutes=15, seconds=30))
    after = await alerts(hub)
    assert len(after) == 4 and sum("recovered" in a for a in after) == 2
    await run(hub, NOW + timedelta(hours=4, minutes=17))
    assert await alerts(hub) == after  # once
    # a second incident is a new incident
    await run(hub, NOW + timedelta(hours=7))
    assert len(await alerts(hub)) == 6


async def test_a_machine_that_was_long_gone_before_it_was_seen_is_retired_not_alerted(hub):
    await report(hub, "oldbox", NOW - timedelta(days=9))
    for m in range(0, 600, 60):
        await run(hub, NOW + timedelta(minutes=m))
    assert await alerts(hub) == []


async def test_nothing_is_said_in_the_first_minutes_after_the_hub_starts(hub):
    await report(hub, "mini", NOW - timedelta(hours=3))
    vitals._started = NOW - timedelta(seconds=30)
    await vitals.sweep(hub.db, State(hub.db), NOW)
    assert await alerts(hub) == []
    await run(hub, NOW)
    assert len(await alerts(hub)) == 2


async def test_a_reporting_machine_says_nothing(hub):
    await report(hub, "mini", NOW - timedelta(seconds=20))
    await run(hub, NOW)
    assert await alerts(hub) == []


async def test_a_failed_notice_is_tried_again_and_a_sent_one_never_twice(hub, monkeypatch):
    from hub.messages import system_posts

    await report(hub, "mini", NOW - timedelta(hours=2))
    real, boom = system_posts.notify_owner, {"on": True}

    async def flaky(*a, **kw):
        if boom["on"]:
            raise RuntimeError("the notice could not be sent")
        return await real(*a, **kw)

    monkeypatch.setattr(system_posts, "notify_owner", flaky)
    with pytest.raises(RuntimeError):
        await run(hub, NOW)
    assert await alerts(hub) == []  # nothing went out ...
    assert (
        await hub.db.fetchone("SELECT 1 FROM hub_state WHERE key='machine_silent:mini'") is None
    )  # ... so it is not remembered
    boom["on"] = False
    await run(hub, NOW + timedelta(minutes=1))  # the next tick tells it
    told = await alerts(hub)
    assert sorted(told) == ["machine_silent@dm:ayman:system", "machine_silent@room-ops"]
    await run(hub, NOW + timedelta(minutes=2))
    assert await alerts(hub) == told  # and only once
    # the same for the recovery: a failed one is retried until it is told
    await report(hub, "mini", NOW + timedelta(minutes=10))
    boom["on"] = True
    for m in (10, 26):
        await report(hub, "mini", NOW + timedelta(minutes=m))
        with pytest.raises(RuntimeError):
            await run(hub, NOW + timedelta(minutes=m, seconds=10))
        if m == 10:  # good from here on
            boom["on"] = False
            await run(hub, NOW + timedelta(minutes=m, seconds=20))
            boom["on"] = True
    assert await alerts(hub) == told
    boom["on"] = False
    await run(hub, NOW + timedelta(minutes=26, seconds=40))
    assert sum("recovered" in a for a in await alerts(hub)) == 2
    await run(hub, NOW + timedelta(minutes=27))
    assert sum("recovered" in a for a in await alerts(hub)) == 2


async def test_a_raise_in_the_vitals_sweep_never_skips_the_sweeps_after_it(hub, monkeypatch):
    from hub.machines import vitals as v
    from hub.messages import attachments
    from hub.teams import sweep

    seen = []

    async def boom(*a, **kw):
        raise RuntimeError("vitals broke")

    async def later(*a, **kw):
        seen.append("attachments")

    monkeypatch.setattr(v, "sweep", boom)
    monkeypatch.setattr(attachments, "sweep_pending", later)
    await sweep.sweep_once(hub.app.state)  # does not raise
    assert seen == ["attachments"]


# ----- CONNECTOR-RENAME: a core service down for over five minutes
async def put_metrics(hub, host: str, down: list[str] | None, at: datetime) -> None:
    import json

    metrics = {} if down is None else {"services": {"down": down}}
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,?)"
            " ON CONFLICT(host) DO UPDATE SET last_report_at=excluded.last_report_at, metrics=excluded.metrics",
            (host, iso(at), json.dumps(metrics)),
        )


async def svc_alerts(hub) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT json_extract(data,'$.alert') AS a, room_id FROM messages WHERE kind='system' AND json_extract(data,'$.alert') LIKE 'service_%' ORDER BY seq"
    )
    return [f"{r['a']}@{r['room_id']}" for r in rows]


async def svc_run(hub, at: datetime, down: list[str] | None) -> None:
    await put_metrics(hub, "mini", down, at)
    vitals._started = at - timedelta(days=1)
    await vitals.sweep_services(hub.db, State(hub.db), at)


async def test_a_core_service_down_over_five_minutes_is_told_once_and_recovery_once(hub):
    await svc_run(hub, NOW, ["neo4j"])
    await svc_run(hub, NOW + timedelta(minutes=4), ["neo4j"])
    assert await svc_alerts(hub) == []  # under five minutes
    await svc_run(hub, NOW + timedelta(minutes=6), ["neo4j"])
    told = await svc_alerts(hub)
    assert sorted(told) == ["service_down@dm:ayman:system", "service_down@room-ops"]
    for m in range(7, 90, 3):  # an hour of ticks: no flood
        await svc_run(hub, NOW + timedelta(minutes=m), ["neo4j"])
    assert await svc_alerts(hub) == told
    body = (
        await hub.db.fetchone(
            "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND body LIKE '%neo4j%'"
        )
    )["body"]
    assert "neo4j" in body and "5 minutes" in body
    await svc_run(hub, NOW + timedelta(minutes=95), [])
    assert await svc_alerts(hub) == told  # the all-clear waits until it has lasted for 15 minutes
    await svc_run(hub, NOW + timedelta(minutes=110), [])
    after = await svc_alerts(hub)
    assert len(after) == 4 and sum("recovered" in a for a in after) == 2
    await svc_run(hub, NOW + timedelta(minutes=113), [])
    assert await svc_alerts(hub) == after  # once


async def test_a_blip_a_silent_machine_and_an_old_supervisor_say_nothing_about_services(hub):
    await svc_run(hub, NOW, ["hub-node"])
    await svc_run(
        hub, NOW + timedelta(minutes=3), []
    )  # back inside five minutes: nothing, and the memory is cleared
    await svc_run(hub, NOW + timedelta(minutes=20), [])
    assert await svc_alerts(hub) == []
    await svc_run(
        hub, NOW + timedelta(minutes=30), None
    )  # a supervisor that does not report services
    await svc_run(hub, NOW + timedelta(minutes=45), None)
    assert await svc_alerts(hub) == []
    # a machine that stopped reporting: its stale 'down' list is not told as a service alert
    await put_metrics(hub, "mini", ["neo4j"], NOW - timedelta(hours=3))
    for m in (0, 10, 20):
        await vitals.sweep_services(hub.db, State(hub.db), NOW + timedelta(minutes=m))
    assert await svc_alerts(hub) == []


async def test_several_services_down_together_are_one_notice(hub):
    await svc_run(hub, NOW, ["neo4j", "brain-mcp"])
    await svc_run(hub, NOW + timedelta(minutes=6), ["neo4j", "brain-mcp"])
    assert len(await svc_alerts(hub)) == 2  # one owner notice + one #ops line, not one per service


async def test_a_failed_service_notice_is_retried_and_a_sent_one_never_repeats(hub, monkeypatch):
    from hub.messages import system_posts

    real, boom = system_posts.notify_owner, {"on": True}

    async def flaky(*a, **kw):
        if boom["on"]:
            raise RuntimeError("no notice")
        return await real(*a, **kw)

    monkeypatch.setattr(system_posts, "notify_owner", flaky)
    await svc_run(hub, NOW, ["librarian"])
    with pytest.raises(RuntimeError):
        await svc_run(hub, NOW + timedelta(minutes=6), ["librarian"])
    assert await svc_alerts(hub) == []
    boom["on"] = False
    await svc_run(hub, NOW + timedelta(minutes=7), ["librarian"])
    told = await svc_alerts(hub)
    assert len(told) == 2
    await svc_run(hub, NOW + timedelta(minutes=8), ["librarian"])
    assert await svc_alerts(hub) == told
