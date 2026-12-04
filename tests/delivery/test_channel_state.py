# ruff: noqa: F811
"""CHANNEL-PLUGIN: the hub side: what a session reports about its channel, the health line, and the ladder counting a message as
delivered by the channel only when the session proved it displayed it."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

from hub.delivery import channel_state, ladder
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.delivery.test_ladder import E1, LEAD, RUNGS, dm, items, ready


async def report(hub, who: str, **body):
    r = await hub.client.put("/v1/agents/me/channel", headers=hub.h(who), json=body)
    assert r.status_code == 200, r.text


async def test_a_session_that_wanted_a_channel_and_has_none_is_named_with_the_reason(hub):
    await report(
        hub,
        hub.admin,
        wanted=True,
        registered=False,
        via="plugin",
        reason="managed settings file missing",
    )
    bad = await channel_state.problems(hub.db)
    assert [p["why"] for p in bad] == ["managed settings file missing"]
    assert "Channel not live where it should be" in await channel_state.line(hub.db)


async def test_a_live_report_is_quiet_and_a_stale_one_is_named(hub):
    await report(hub, hub.admin, wanted=True, registered=True, via="plugin")
    assert await channel_state.problems(hub.db) == [] and await channel_state.line(hub.db) == ""
    later = datetime.now(UTC) + timedelta(seconds=channel_state.STALE_S + 30)
    assert [p["why"] for p in await channel_state.problems(hub.db, later)] == [
        "no report for over 4 minutes"
    ]


async def test_a_session_that_never_wanted_one_is_never_a_problem(hub):
    await report(hub, hub.admin, wanted=False, registered=False)
    assert await channel_state.problems(hub.db) == []


async def test_a_message_the_session_proved_it_displayed_ends_its_ladder_item_and_others_keep_climbing(
    hub,
):
    base = await ready(hub)
    room = await dm(hub, LEAD, E1)
    _, shown = await add_message(hub, LEAD, room=room)
    _, other = await add_message(hub, LEAD, room=room)
    await ladder.sweep(hub.db, base + timedelta(seconds=RUNGS[0]))
    async with (
        hub.db.write() as c
    ):  # what the session's hooks report from its transcript (peek ?shown=)
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'x')",
            (f"displayed:{E1}", json.dumps([await _id(hub, shown)])),
        )
    await ladder.sweep(hub.db, base + timedelta(seconds=RUNGS[0] + 1))
    got = await items(hub)
    assert got[(E1, shown)]["done_at"] is not None  # carried by the channel: settled
    assert got[(E1, other)]["done_at"] is None  # nothing proved for this one: still climbing


async def _id(hub, seq: int) -> str:
    return (await hub.db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,)))["id"]
