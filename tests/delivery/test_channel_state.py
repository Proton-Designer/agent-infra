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
    assert "1" in got[(E1, shown)]["fired"].split(
        ","
    )  # rung 1 is stamped on the proof, never at open
    assert "1" not in got[(E1, other)]["fired"].split(",")  # and never on a message nothing proved


async def _id(hub, seq: int) -> str:
    return (await hub.db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,)))["id"]


async def test_a_registered_session_that_never_showed_anything_is_named_once_messages_are_old_enough(
    hub,
):
    """The command line says registered; only a message shown in the session confirms it (a plugin not enabled reads like this)."""
    base = await ready(hub)
    room = await dm(hub, LEAD, E1)
    await add_message(hub, LEAD, room=room)
    await ladder.sweep(hub.db, base + timedelta(seconds=5))
    await put_report(hub, E1, base)
    assert (
        await channel_state.problems(hub.db, base + timedelta(seconds=60)) == []
    )  # too soon to say
    later = base + timedelta(seconds=channel_state.UNCONFIRM_S + 60)
    await put_report(hub, E1, later)  # a fresh report: it is still alive
    bad = await channel_state.problems(hub.db, later)
    assert [p["why"] for p in bad] == [
        "registered by its command line, but no message was ever shown in it"
    ]
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'x')",
            (f"displayed:{E1}", json.dumps(["01HXXXXXXXXXXXXXXXXXXXXXXX"])),
        )
    assert await channel_state.problems(hub.db, later) == []  # one shown message confirms it


async def put_report(hub, agent: str, at) -> None:
    """What PUT /v1/agents/me/channel stores, for an agent this fixture has no token for."""
    value = json.dumps(
        {
            "wanted": True,
            "registered": True,
            "via": "plugin",
            "reason": "",
            "at": at.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        }
    )
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,'x') ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (f"channel:{agent}", value),
        )
