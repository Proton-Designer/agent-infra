# ruff: noqa: F811
"""WAKE-IDLE-FAST: a message to a known-idle team member without a push channel rings the doorbell at once (seconds), not after the
30 s + 120 s waits of rungs 1 and 2 that cannot reach an idle session. Busy members and members with a live channel keep the ladder."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.delivery import hook_presence, ladder
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.delivery.test_ladder import E1, LEAD, dm, ready


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def fresh(hub, agent: str = E1, age_s: float = 5) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE team_member_state SET reported_at=? WHERE agent_id=?",
            (iso(datetime.now(UTC) - timedelta(seconds=age_s)), agent),
        )


async def send(hub) -> int:
    _, seq = await add_message(hub, LEAD, room=await dm(hub, LEAD, E1), body="hello")
    return seq


async def test_an_idle_member_without_a_channel_is_rung_within_seconds(hub):
    base = await ready(hub)
    await fresh(hub)
    seq = await send(hub)
    taken = await ladder.sweep(hub.db, base + timedelta(seconds=3))
    assert taken == [(seq, E1, 3)]  # rung 3 = the doorbell, 3 s after the send, not 150 s
    assert await ladder.collect_doorbells(hub.db, [E1], base + timedelta(seconds=4)) == [E1]
    host = (await hub.db.fetchone("SELECT host FROM teams WHERE id='kg2'"))["host"]
    assert host is not None


async def test_the_host_poll_gets_the_request_once(hub):
    base = await ready(hub)
    await fresh(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET host='mini' WHERE id='kg2'")
    await send(hub)
    await ladder.sweep(hub.db, base + timedelta(seconds=3))
    at = base + timedelta(seconds=4)
    assert await ladder.collect_for_host(hub.db, "mini", at) == [E1]
    assert await ladder.collect_for_host(hub.db, "mini", at) == []  # handed out once
    assert await ladder.collect_for_host(hub.db, "elsewhere", at) == []


async def test_a_busy_member_waits_for_the_hook_drain_as_before(hub):
    base = await ready(hub)
    await fresh(hub)
    await hook_presence.record(hub.db, E1, "working")
    await send(hub)
    assert await ladder.sweep(hub.db, base + timedelta(seconds=3)) == []
    assert await hub.db.fetchall("SELECT * FROM ladder_doorbells") == []
    taken = await ladder.sweep(hub.db, base + timedelta(seconds=31))
    assert [t[2] for t in taken] == [
        2
    ]  # the normal ladder: rung 2 at 30 s, the doorbell only later


async def test_a_member_with_a_live_channel_keeps_the_ladder(hub):
    base = await ready(hub)
    await fresh(hub)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO presence(agent_id, status, connected, connection_kind, heartbeat_at) VALUES (?,?,1,'channel',?)"
            " ON CONFLICT(agent_id) DO UPDATE SET connected=1, connection_kind='channel'",
            (E1, "idle", iso(base)),
        )
    await send(hub)
    assert await ladder.sweep(hub.db, base + timedelta(seconds=3)) == []


async def test_a_stale_pane_reading_is_not_known_idle(hub):
    base = await ready(hub)
    await fresh(hub, age_s=600)  # the host has not looked for 10 minutes
    await send(hub)
    assert await ladder.sweep(hub.db, base + timedelta(seconds=3)) == []


async def test_the_doorbell_route_is_for_a_host_and_off_with_the_ladder(hub):
    base = await ready(hub)
    await fresh(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET host='mini' WHERE id='kg2'")
    await send(hub)
    await ladder.sweep(hub.db, base + timedelta(seconds=3))
    plain = await hub.make("plainbox", scopes=["hub:read"])
    assert (
        await hub.client.get("/v1/doorbells?host=mini", headers=hub.h(plain))
    ).status_code == 403
    hub.app.state.settings.wake_ladder = False
    got = await hub.client.get("/v1/doorbells?host=mini", headers=hub.h(hub.admin))
    assert got.json() == {"doorbells": []}
    hub.app.state.settings.wake_ladder = True
    got = await hub.client.get("/v1/doorbells?host=mini", headers=hub.h(hub.admin))
    assert got.status_code == 200 and got.json() == {"doorbells": [E1]}, got.text
