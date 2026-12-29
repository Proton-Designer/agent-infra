"""Investigator A repro (item 4): ways to a send-only address that are neither forwarded nor said to be unread."""

import pytest

from hub.messages import forward
from tests.hubtest import as_
from tests.messages.test_send_only_forward import dm, env, rows  # noqa: F401


async def post(c, sender, body="x", **kw):
    r = await c.post("/v1/rooms/room-general/messages", json={"body": body, **kw}, headers=as_(sender))
    assert r.status_code == 201, r.text
    return r.json()


async def test_4a_a_reply_in_its_thread_reaches_the_reader(env):  # noqa: F811
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    root = await post(c, "carol", "a question")
    await post(c, "alice", "the answer", thread_root=root["id"])
    assert len(await rows(db, "alice", "dave")) == 1


async def test_4b_a_mention_of_a_send_only_agent_without_reader_is_said(env):  # noqa: F811
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", None, True)
    sent = await post(c, "alice", "@carol do it", mentions=["carol"])
    assert "unreachable" in str(sent)


async def test_4c_a_live_voice_front_end_that_never_reads_is_said(env):  # noqa: F811
    """What jarvis-mini was: connected, posts, never reads, no wake. Nobody set send_only for the next one."""
    c, db, _ = env
    async with db.write() as w:
        await w.execute("UPDATE agents SET kind='voice' WHERE id='carol'")
        await w.execute(
            "INSERT OR REPLACE INTO presence(agent_id, status, connected, heartbeat_at)"
            " VALUES ('carol','idle',1,strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
        )
    assert (await dm(c, "alice", "carol"))["delivery"]["state"] == "unreachable"


async def test_4d_HOLDS_dm_and_mention_are_copied(env):  # noqa: F811
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    await dm(c, "alice", "carol")
    await post(c, "bob", "@carol", mentions=["carol"])
    assert len(await rows(db, "alice", "dave")) == 1 and len(await rows(db, "bob", "dave")) == 1
