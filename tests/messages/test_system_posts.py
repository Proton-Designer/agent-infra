"""TASK-235: what the hub says about Ayman or any agent goes to Ayman only; #ops (every agent reads it) gets fixed lines."""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from pathlib import Path

import pytest

from hub.delivery.inbox import fetch_inbox
from hub.messages import system_posts
from tests.hubtest import hub

HUB = Path(__file__).resolve().parents[2] / "hub"
SECRET = "title-of-private-work"

# Every statement in hub/ that inserts a message, and who can read what it writes. A new one fails here on purpose:
# post through system_posts (notify_owner / dispatch_owner / insert_shared), or add it with the reason it cannot leak.
KNOWN_INSERTS = {
    "messages/system_posts.py": 1,  # owner DM, or fixed SHARED_TEXT
    "messages/service.py": 1,  # an agent's or Ayman's own send, with room permissions
    "messages/forward.py": 1,  # the sender's own words, into the sender's DM with the reader, under the contact policy
    "delivery/tasks.py": 1,  # task_update in the task's own room
    "delivery/reaper.py": 1,  # hand-over notices into the room / DM concerned
    "delivery/librarian.py": 1,  # system DM to the librarian: a count
    "teams/pipeline.py": 1,  # a team's own room
    "teams/identity.py": 1,  # a team's own room
}


@pytest.mark.guard
def test_no_new_way_to_insert_a_message_appears_unnoticed():
    found = Counter()
    for p in HUB.rglob("*.py"):
        n = len(re.findall(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+messages\b(?!_)", p.read_text()))
        if n:
            found[p.relative_to(HUB).as_posix()] = n
    assert dict(found) == KNOWN_INSERTS


def test_the_shared_room_path_takes_a_key_not_text():
    assert set(system_posts.SHARED_TEXT) == {
        "public_exposure_failed",
        "public_exposure_recovered",
        "email_bridge_auth",
        "connector_disconnected",
        "reach_all_ok",
        "reach_failures",
        "slack_ring_expired",
        "slack_peer_changed",
        "slack_reply_dropped",
        "machine_silent",
        "machine_recovered",
        "hub_away",
        "loop_returned",
        "service_down",
        "service_recovered",
        "plan_normal",
        "plan_conserve",
        "plan_exhausted",
    }
    for text in system_posts.SHARED_TEXT.values():
        assert "{" not in text and len(text) <= 300


async def test_an_owner_notice_reaches_ayman_and_nobody_else(tmp_path):
    async with hub(tmp_path) as (_c, db):
        assert await system_posts.notify_owner(
            db, None, SECRET, {"alert": "needs-you:t1"}, cls="report"
        )
        for who in ("alice", "pub", "spectre"):
            got = await fetch_inbox(
                db, who, since=0, room=None, mentions_only=False, limit=100, show_all=True
            )
            assert not any(SECRET in m["content"] for m in got), who
        mine = await fetch_inbox(db, "ayman", since=0, room=None, mentions_only=False, limit=100)
        assert [m["content"] for m in mine] == [SECRET]
        members = await db.fetchall(
            "SELECT agent_id FROM members WHERE room_id=?", (system_posts.OWNER_ROOM,)
        )
        assert sorted(r["agent_id"] for r in members) == ["ayman", "system"]


async def test_a_shared_post_cannot_carry_text(tmp_path):
    async with hub(tmp_path) as (_c, db):
        async with db.write() as c:
            with pytest.raises(KeyError):
                await system_posts.insert_shared(c, SECRET)
        async with db.write() as c:
            await system_posts.insert_shared(c, "slack_ring_expired")
        rows = await db.fetchall("SELECT body FROM messages WHERE room_id='room-ops'")
        assert [r["body"] for r in rows] == [system_posts.SHARED_TEXT["slack_ring_expired"]]


async def test_a_hub_without_an_owner_posts_nothing_rather_than_somewhere_else(tmp_path):
    from hub.db import migrate
    from hub.db.conn import Database

    db = await Database.open(str(tmp_path / "bare.db"))
    await migrate.migrate(db)
    await migrate.seed(db)
    try:
        assert await db.fetchone("SELECT 1 FROM agents WHERE id='ayman'") is None
        assert (
            await system_posts.notify_owner(db, None, SECRET, {"alert": "x"}, cls="report") is None
        )
        assert await db.fetchone("SELECT 1 FROM messages WHERE body=?", (SECRET,)) is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_a_loop_that_returned_is_said_in_ops_and_a_dead_one_is_not(tmp_path):
    from hub import alive  # here: imported first, it closes a cycle in the imports above

    async def returns() -> None:
        return

    async def dies() -> None:
        raise RuntimeError("no")

    async with hub(tmp_path) as (_c, db):
        watch = alive.open_hub()
        said: list[asyncio.Task[None]] = []
        watch.on_return = lambda: said.append(
            asyncio.create_task(system_posts.say_shared(db, None, "loop_returned"))
        )
        alive.start("bridge", 60, returns())
        alive.start("dead", 60, dies())
        await asyncio.sleep(0.01)
        await asyncio.gather(*said)
        rows = await db.fetchall(
            "SELECT room_id, body FROM messages WHERE kind='system' AND body LIKE 'A part of the hub%'"
        )
        assert [(r["room_id"], r["body"]) for r in rows] == [
            (system_posts.OPS_ROOM, system_posts.SHARED_TEXT["loop_returned"])
        ]
