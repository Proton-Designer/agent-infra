# ruff: noqa: F811
"""Reviewer 1: 1f / 1i with HUB_ATTENTION on (production) and off, the whole way to the phone: lapse by the real path, the
alarm by the real sweep, the push by the real dispatcher. Counts ntfy POSTs to Ayman."""

import pytest

from hub.messages import attention
from tests.delivery.test_repro_A_received import quiet_sweep as sweep
from tests.delivery.test_repro_A_received import stamp
from tests.delivery.test_wake import NTFY, rig  # noqa: F401
from tests.delivery.test_wake_github import _duet, _ops, gh  # noqa: F401


async def owner_lines(gh):
    from hub.messages import system_posts

    return [r["seq"] for r in await gh.hub.db.fetchall(
        "SELECT seq FROM messages WHERE room_id=? ORDER BY seq", (system_posts.OWNER_ROOM,))]


async def push_all(gh, done):
    """Every new owner line goes to the dispatcher under test, as `run` would do; returns the ntfy posts so far."""
    for seq in await owner_lines(gh):
        if seq not in done:
            done.add(seq)
            await gh.d.on_message(seq)
    await gh.d.tick()
    return [c for c in gh.calls if "ntfy" in str(c.url)]


@pytest.mark.parametrize("lapsed_first", [False, True], ids=["HOLDS-no-lapse", "lapse-first"])
@pytest.mark.parametrize("on", [True, False], ids=["attention-on", "attention-off"])
async def test_ayman_dm_unread_after_a_lapse_over_chatter(gh, on, lapsed_first):
    attention.configure(on, 8, "00:00-00:00", "America/Chicago")
    try:
        gh.d.retry_schedule = ()
        await _duet(gh)
        await gh.set_wake("ayman", NTFY)
        await gh.set_notify("room-general", "duet", "all")
        done: set[int] = set()
        if lapsed_first:
            await gh.say("sender", "room-general")
            for _ in range(3):
                gh.clock.advance(21 * 60)
                await gh.d.tick()
            assert len(await _ops(gh, "doorbell_lapsed")) == 1
        lapse_pushes = len(await push_all(gh, done))
        gh.clock.advance(3700)
        room = await gh.dm("ayman", "duet")
        await stamp(gh, await gh.say("ayman", room))
        for _ in range(12):  # 12 h
            gh.clock.advance(3600)
            await sweep(gh)
            total = len(await push_all(gh, done))
        print(f"RESULT attention={on} lapse_first={lapsed_first}: pushes for the lapse {lapse_pushes}, for Ayman's own unread DM {total - lapse_pushes}")
        assert total - lapse_pushes >= 1
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def test_HOLDS_a_fresh_dm_is_alarmed_before_the_lapse(gh):
    """The ordinary Duet case (item 6): the DM itself is what goes unread. Alarm at 15 min, lapse at 45 min or later: he is told."""
    attention.configure(True, 8, "00:00-00:00", "America/Chicago")
    try:
        await gh.set_wake("ayman", NTFY)
        room = await _duet(gh)
        await stamp(gh, await gh.say("sender", room))
        done: set[int] = set()
        for _ in range(60):
            gh.clock.advance(120)
            await gh.d.tick()
            await sweep(gh)
            pushes = await push_all(gh, done)
        assert len(pushes) == 1
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")
