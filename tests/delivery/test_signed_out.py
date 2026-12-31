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
    await pass_time(rig, 10)  # less than RETRY_S in all: the lapse has its own test
    assert rig.posts == []
    restart(rig)
    await pass_time(rig, 5)
    assert rig.posts == []
    await signed_out.mark(rig.hub.db, bob, True)
    await pass_time(rig, 1)
    assert len(rig.posts) == 1  # one ring for both messages, at once


async def test_the_word_lapses_and_what_waited_goes(rig):
    """After a new login the session sits at its prompt: nothing says "back", so the hold has to end by itself."""
    await held(rig)
    await pass_time(rig, signed_out.RETRY_S / 60 - 2)
    assert rig.posts == []
    await pass_time(rig, 8)
    assert len(rig.posts) == 1


async def test_a_ring_lost_to_a_failed_turn_is_made_again(rig):
    await rig.agent("bob")
    room = await rig.dm("sender", "bob")
    await rig.say("sender", room)
    assert len(rig.posts) == 1
    await signed_out.mark(rig.hub.db, "bob", False, at=rig.clock().timestamp())  # that turn failed
    await pass_time(rig, signed_out.RETRY_S / 60 - 1)
    assert len(rig.posts) == 1
    await pass_time(rig, 3)
    assert len(rig.posts) == 2  # still unread


async def test_saying_back_when_nothing_was_said_moves_no_wake(rig):
    await rig.agent("bob")
    async with rig.hub.db.write() as c:
        await c.execute("INSERT INTO wake_held(agent_id, due, data) VALUES ('bob', 99, '{}')")
    await signed_out.mark(rig.hub.db, "bob", True)
    row = await rig.hub.db.fetchone("SELECT due FROM wake_held WHERE agent_id='bob'")
    assert row["due"] == 99
