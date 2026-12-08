"""THREAD-RING: a reply in a thread I am part of rings me, in every place that decides ringing, and all of them agree.

Room: a group room where everybody is notify=mentions (the Duet case: root #4975 in spectre-desk, replies without a mention).
Roles: `root` sent the thread's root, `early` replied in it, `owner` is the assignee of a task root, `bystander` is only a member."""

# ruff: noqa: F811
from __future__ import annotations

import json
from datetime import UTC, datetime

from hub.db.util import new_id, now
from hub.delivery import addressed, inbox, ladder, queue
from tests.delivery.conftest import add_message
from tests.delivery.test_wake import rig  # noqa: F401  (fixture)

ROOM = "room-brain-updates"
WHO = ("root", "early", "owner", "bystander", "replier")


async def reply(hub, sender: str, root: str, body: str = "a reply", mentions=None) -> int:
    """A thread reply as the send path stores it: thread_root = the root's id, no mention."""
    async with hub.db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, thread_root, created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (new_id(), ROOM, sender, "text", body, json.dumps(mentions or []), root, now()),
        )
        assert cur.lastrowid is not None
        return cur.lastrowid


async def world(rig):
    """Everybody listens at 'mentions' only. Returns ids of a plain root (by `root`) and of a task root (by `root`, assigned to `owner`)."""
    for a in WHO:
        await rig.agent(a)
        await rig.set_notify(ROOM, a, "mentions")
    plain, _ = await add_message(rig.hub, "root", room=ROOM, body="root of the thread")
    task, _ = await add_message(rig.hub, "root", room=ROOM, body="a task", kind="task", task=True)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE tasks SET assignee_id='owner' WHERE message_id=?", (task,))
    await reply(
        rig.hub, "early", plain, "early reply"
    )  # makes `early` part of the thread (silent: nobody had a ring for it yet)
    return plain, task


async def woken(rig, seq: int) -> set[str]:
    rig.clock.advance(3600)  # past the per-agent wake spacing: each message is judged on its own
    before = {r["id"] for r in await rig.log()}
    await rig.d.on_message(seq)
    return {r["agent_id"] for r in await rig.log() if r["id"] not in before}


async def test_a_thread_reply_rings_the_root_author_an_earlier_replier_and_the_task_assignee_not_the_replier(
    rig,
):
    plain, task = await world(rig)
    seq = await reply(rig.hub, "replier", plain)
    assert await woken(rig, seq) == {
        "root",
        "early",
    }  # not `replier` (its own), not `bystander` (plain chatter), not `owner`
    seq = await reply(rig.hub, "replier", task)
    assert await woken(rig, seq) == {
        "root",
        "owner",
    }  # the task's root author and its assignee; `early` is in another thread


async def test_plain_group_chatter_and_a_reply_by_a_stranger_to_the_thread_ring_nobody(rig):
    await world(rig)
    _, seq = await add_message(rig.hub, "bystander", room=ROOM, body="chatter")
    assert await woken(rig, seq) == set()
    # a root nobody here wrote and nobody replied in: its reply is not for any of them
    await rig.agent("author")
    await rig.set_notify(ROOM, "author", "mentions")
    other, _ = await add_message(rig.hub, "author", room=ROOM, body="someone else's root")
    got = await woken(rig, await reply(rig.hub, "replier", other))
    assert got == {"author"}  # the root's author, nobody else


async def test_a_muted_member_is_not_rung_by_its_thread(rig):
    plain, _ = await world(rig)
    await rig.set_notify(ROOM, "root", "none")
    assert "root" not in await woken(rig, await reply(rig.hub, "replier", plain))


async def test_every_place_that_decides_ringing_agrees_on_who_a_thread_reply_is_for(rig):
    """Same fixture, one message: the wake dispatcher, the inbox (mentions_only), the hooks' "for you" count, the queue position,
    the ladder and the SQL predicate itself name the same recipients."""
    hub = rig.hub
    plain, task = await world(rig)
    await ladder.sweep(hub.db)  # the ladder's cursor starts here
    seqs = [await reply(hub, "replier", plain), await reply(hub, "replier", task)]
    expected = [{"root", "early"}, {"root", "owner"}]
    for seq, want in zip(seqs, expected, strict=True):
        # the wake dispatcher
        assert await woken(rig, seq) == want
        # the shared predicate, per agent
        assert {a for a in WHO if await addressed.thread_reply_for(hub.db, seq, a)} == want
        # the inbox that channels and doorbells read (mentions_only) and the count the Stop/UserPrompt hooks print
        for a in WHO:
            got = await inbox.fetch_inbox(
                hub.db, a, since=None, room=None, mentions_only=True, limit=50
            )
            assert (seq in {e["seq"] for e in got}) == (a in want), a
    for a in WHO:
        counts = await inbox.peek_counts(hub.db, a)
        # root: early's reply + the two replies; early: the replier's plain-thread reply only; owner: the task reply
        # replier: early's reply, a thread it later joined (the same retroactive rule admission control always had)
        mine = {"root": 3, "early": 1, "owner": 1, "replier": 1}.get(a, 0)
        assert counts["for_me"] == mine, (a, counts)
        # the ladder opens an item for exactly the agents it is for
    await ladder.sweep(hub.db, datetime.now(UTC))
    opened = {
        (r["agent_id"], r["seq"])
        for r in await hub.db.fetchall("SELECT agent_id, seq FROM ladder_items")
    }
    for seq, want in zip(seqs, expected, strict=True):
        assert {a for (a, s) in opened if s == seq} == want
    # queue position counts a thread reply ahead of a later one, for a recipient only
    assert (
        await queue.position(hub.db, "root", seqs[1]) == 2
    )  # early's reply and the first replier reply are ahead
    assert await queue.position(hub.db, "bystander", seqs[1]) == 0
