"""SIGNED-OUT-HOLD: a signed-out session is not rung (each ring is a failed turn); what waited goes once it works again."""
# ruff: noqa: F811  (pytest fixtures imported from the sibling wake test modules)

from hub.delivery import signed_out
from tests.delivery.test_wake import rig  # noqa: F401
from tests.delivery.test_wake_kept import pass_time, restart


async def held(rig) -> tuple[str, str]:
    await rig.agent("bob")
    room = await rig.dm("sender", "bob")
    await signed_out.mark(rig.hub.db, "bob", False, at=rig.clock().timestamp())
    await rig.say("sender", room)
    return "bob", room


async def test_no_ring_while_signed_out_and_one_when_it_works_again(rig):
    bob, room = await held(rig)
    await rig.say("sender", room)
    await pass_time(rig, 30)
    assert rig.posts == []
    restart(rig)
    await pass_time(rig, 10)
    assert rig.posts == []
    await signed_out.mark(rig.hub.db, bob, True)
    await pass_time(rig, 1)
    assert len(rig.posts) == 1  # one ring for both messages, at once


async def test_the_word_lapses(rig):
    await held(rig)
    await pass_time(rig, signed_out.TTL_S / 60 + 10, step=300)
    assert len(rig.posts) == 1


async def test_saying_back_when_nothing_was_said_moves_no_wake(rig):
    await rig.agent("bob")
    async with rig.hub.db.write() as c:
        await c.execute("INSERT INTO wake_held(agent_id, due, data) VALUES ('bob', 99, '{}')")
    await signed_out.mark(rig.hub.db, "bob", True)
    row = await rig.hub.db.fetchone("SELECT due FROM wake_held WHERE agent_id='bob'")
    assert row["due"] == 99
