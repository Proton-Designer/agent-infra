# ruff: noqa: F811
"""Reviewer 1: 7c and 7d without looking at internals; 1g for any push; 2a with the channel alive; 2b's other net; 1h for Ayman."""

import asyncio

import pytest

from hub.delivery.inbox import record_displayed
from hub.delivery.wake import WakeDispatcher
from hub.messages import attention
from tests.delivery.test_repro_A_received import mid, owner_push, quiet_sweep, stamp
from tests.delivery.test_ring_dm_now import TMUX, tried
from tests.delivery.test_unread_alarm import dm
from tests.delivery.test_wake import POLICY, public_dns, rig, seen  # noqa: F401
from tests.delivery.test_wake_github import WAKE as GITHUB
from tests.delivery.test_wake_github import _duet, gh  # noqa: F401


async def test_7c_behaviour(gh, monkeypatch):
    from hub.agents import service

    async def nothing(*_a):
        return None

    app_d = gh.hub.app.state.wake  # production has ONE dispatcher; the rig's app runs a second one on the same database
    monkeypatch.setattr(app_d, "on_message", nothing)
    monkeypatch.setattr(app_d, "tick", nothing)

    token = (await service.create_permanent(
        gh.hub.db, "test", id="cloudy", kind="claude_app", tier="public",
        scopes=["hub:read", "hub:send"], wake=GITHUB)).token
    room = await gh.dm("sender", "cloudy")
    waiting = asyncio.create_task(gh.hub.client.get("/v1/inbox?wait=1&room=room-general", headers=gh.hub.h(token)))
    while not gh.hub.app.state.notifier.is_listening("cloudy"):  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    await gh.say("sender", room)
    assert (await waiting).json()["messages"] == []
    for _ in range(30):
        gh.clock.advance(120)
        await gh.d.tick()
    assert len(gh.calls) >= 1


@pytest.mark.parametrize("restart", [False, True], ids=["HOLDS-no-restart", "restart"])
async def test_7d_behaviour(gh, restart):
    room = await _duet(gh)
    first = await gh.say("sender", room)
    gh.clock.advance(20)
    await seen(gh, "duet", 1)
    async with gh.hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=? WHERE agent_id='duet' AND room_id=?", (first, room))
    await gh.say("sender", room)
    assert len(gh.calls) == 1
    if restart:
        old = gh.d
        gh.d = WakeDispatcher(gh.hub.db, gh.hub.app.state.notifier, http=old._http, clock=gh.clock, default_tz="UTC",
                              policy=POLICY, resolver=public_dns)
        gh.d._gh_token = old._gh_token
    for _ in range(30):
        gh.clock.advance(120)
        await gh.d.tick()
    assert len(gh.calls) >= 2


async def test_1g_wider_any_owner_push_refused_once_is_lost(rig):
    """Not only the unread alarm: a plain DM to Ayman (attention off), or any judged push, is one ntfy try."""
    posts, handler = await owner_push(rig, 503)
    room = await rig.dm("sender", "ayman")
    await rig.say("sender", room)
    assert len(posts) == 1
    handler.status = 200
    for _ in range(24):
        rig.clock.advance(3600)
        await rig.d.tick()
    assert len(posts) == 2


async def test_HOLDS_2a_with_the_channel_alive_is_not_rung(rig):
    """A message can only be `displayed` by a channel push, and the channel long-polls: is_listening skips the held ring."""
    await rig.agent("bob", TMUX, machine="mini")
    room = await rig.dm("sender", "bob")
    await seen(rig, "bob")
    seq = await rig.say("sender", room)
    await record_displayed(rig.hub.db, "bob", [await mid(rig, seq)])
    ev = asyncio.Event()
    rig.d.notifier._waiters.setdefault("bob", set()).add(ev)  # hub_channel's open long-poll
    rig.clock.advance(80)
    await rig.d.tick()
    assert {t for t, _ in await tried(rig, "bob")} == {"suppressed"}


async def test_HOLDS_2b_the_unread_alarm_does_not_count_a_heartbeat(gh):
    room = await _duet(gh)
    await stamp(gh, await gh.say("sender", room))
    gh.clock.advance(60)
    await seen(gh, "duet", 0)
    gh.clock.advance(1000)
    await quiet_sweep(gh)
    from hub.delivery import unread
    assert "duet" in await unread.outages(gh.hub.db)


async def test_HOLDS_1h_aymans_own_message_is_outside_the_budget(rig):
    attention.configure(True, 0, "00:00-23:59", "UTC")
    try:
        posts, _ = await owner_push(rig, 200)
        room, _seq = await dm(rig, sender="ayman")
        rig.clock.advance(1000)
        await quiet_sweep(rig)
        from hub.messages import system_posts
        row = await rig.hub.db.fetchone("SELECT MAX(seq) AS s FROM messages WHERE room_id=?", (system_posts.OWNER_ROOM,))
        await rig.d.on_message(row["s"])
        assert len(posts) == 1
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")
