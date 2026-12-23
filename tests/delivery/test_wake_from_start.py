# ruff: noqa: F811
"""TEAM-WAKE-FROM-START, hub side: a ring is proven by a read; a registered wake rings what already waited."""

from __future__ import annotations

from datetime import timedelta

from hub.delivery import ladder
from tests.delivery.conftest import add_message, hub
from tests.delivery.test_ladder import E1, E2, RUNGS, climb, dm, ready

__all__ = ["hub"]


async def _bells(hub, at, agent=E1):
    return await ladder.collect_doorbells(hub.db, [agent], at)


async def _state(hub, value: str, agent=E1) -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE team_member_state SET state=? WHERE agent_id=?", (value, agent))


async def test_a_member_still_starting_is_rung_once_it_is_idle(hub):
    base = await ready(hub)
    await _state(hub, "starting")
    room = await dm(hub, E2, E1)
    await add_message(hub, E2, room=room)
    await ladder.sweep(hub.db, base)
    await climb(hub, base)  # rungs 3, 4, 5 with nobody to ring
    assert await _bells(hub, base + timedelta(seconds=700)) == []
    await _state(hub, "idle")
    late = base + timedelta(seconds=900)
    await ladder.sweep(hub.db, late)
    assert await _bells(hub, late) == [E1]


async def test_a_typed_ring_nobody_read_is_rung_again_then_called_undeliverable(hub):
    base = await ready(hub)
    room = await dm(hub, E2, E1)
    await add_message(hub, E2, room=room)
    await ladder.sweep(hub.db, base)
    await climb(hub, base, RUNGS[:2])
    at = base + timedelta(seconds=RUNGS[1] + 5)
    typed = 0
    for _ in range(ladder.MAX_RINGS + 3):
        await ladder.sweep(hub.db, at)
        if await _bells(hub, at):
            typed += 1
            await ladder.record_rings(hub.db, {E1: "rung"}, {E1}, at)
        at += timedelta(seconds=ladder.DOORBELL_GAP_S + 1)
    assert typed == ladder.MAX_RINGS
    assert [(r["agent_id"], r["reason"]) for r in await ladder.undeliverable(hub.db)] == [
        (E1, "no_read")
    ]


async def test_giving_up_marks_only_what_was_rung_for_not_a_new_message(hub):
    base = await ready(hub)
    room = await dm(hub, E2, E1)
    _, old = await add_message(hub, E2, room=room)
    await ladder.sweep(hub.db, base)
    await climb(hub, base)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO ladder_doorbells(agent_id, requested_at, sent_at, last_result, rings) VALUES (?,?,?,'rung',?)",
            (E1, "2020-01-01", "2020-01-01", ladder.MAX_RINGS),
        )
    _, new = await add_message(hub, E2, room=room)
    await ladder.sweep(hub.db, base + timedelta(seconds=2000))
    rows = await hub.db.fetchall(
        "SELECT seq, undeliverable FROM ladder_items WHERE agent_id=?", (E1,)
    )
    assert {r["seq"]: r["undeliverable"] for r in rows} == {old: "no_read", new: None}


async def test_what_waited_before_the_wake_rings_as_soon_as_it_registers(hub):
    base = await ready(hub)
    room = await dm(hub, E2, E1)
    await add_message(hub, E2, room=room)
    assert await ladder.ring_now(hub.db, E1, base)
    assert await _bells(hub, base) == [E1]
