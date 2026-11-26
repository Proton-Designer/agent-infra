"""TASK-228: a repeated send with the same client_msg_id is one message; peek counts match the inbox and carry no text."""

from __future__ import annotations

from hub.delivery.inbox import fetch_inbox
from tests.hubtest import as_, hub


async def dm(c, who, other, body, **kw):
    return await c.post(f"/v1/dm/{other}/messages", json={"body": body, **kw}, headers=as_(who))


async def count(db):
    return (await db.fetchone("SELECT COUNT(*) n FROM messages WHERE room_id LIKE 'dm:%'"))["n"]


async def test_a_retry_with_the_same_id_returns_the_first_message_and_posts_nothing(tmp_path):
    async with hub(tmp_path) as (c, db):
        first = (await dm(c, "alice", "bob", "hello", client_msg_id="k1")).json()
        again = await dm(c, "alice", "bob", "hello", client_msg_id="k1")
        assert again.status_code == 201 and again.json()["duplicate"] is True
        assert (again.json()["id"], again.json()["seq"]) == (
            first["id"],
            first["seq"],
        ) and "duplicate" not in first
        assert await count(db) == 1
        # the id is the sender's own: another sender using it is a new message; without an id every send is new
        assert "duplicate" not in (await dm(c, "bob", "alice", "mine", client_msg_id="k1")).json()
        await dm(c, "alice", "bob", "hello")
        await dm(c, "alice", "bob", "hello")
        assert await count(db) == 4
        async with db.write() as conn:  # after a day the id is free again
            await conn.execute("UPDATE client_msgs SET created_at='2020-01-01T00:00:00.000Z'")
        assert "duplicate" not in (await dm(c, "alice", "bob", "later", client_msg_id="k1")).json()
        assert (await dm(c, "alice", "bob", "x", client_msg_id="y" * 65)).status_code == 422


async def test_a_repeat_is_not_refused_by_the_loop_limit_it_already_passed(tmp_path):
    async with hub(tmp_path) as (c, db):
        sent = []
        for i in range(12):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            r = await dm(c, who, other, f"m{i}", client_msg_id=f"c{i}")
            if r.status_code != 201:
                break
            sent.append((who, other, i))
        who, other, i = sent[-1]
        assert (await dm(c, who, other, f"m{i}", client_msg_id=f"c{i}")).json()["duplicate"] is True


async def test_peek_counts_match_the_inbox_mark_nothing_and_carry_no_text(tmp_path):
    async with hub(tmp_path) as (c, db):
        assert (await c.get("/v1/inbox/peek", headers=as_("bob"))).json() == {
            "for_me": 0,
            "from_ayman": 0,
            "unread": 0,
        }
        r = await c.post(
            "/v1/rooms",
            json={"name": "r", "members": ["bob", "carol", "ayman"]},
            headers=as_("alice"),
        )
        rid = r.json()["id"]

        async def post(who, body, **kw):
            assert (
                await c.post(
                    f"/v1/rooms/{rid}/messages", json={"body": body, **kw}, headers=as_(who)
                )
            ).status_code == 201

        await post("alice", "chatter secretword")
        await post("alice", "you", mentions=["bob"])
        await post("ayman", "from the owner")
        await dm(c, "carol", "bob", "direct")
        got = (await c.get("/v1/inbox/peek", headers=as_("bob"))).json()
        assert got == {"for_me": 3, "from_ayman": 1, "unread": 4}
        read = await fetch_inbox(db, "bob", since=None, room=None, mentions_only=False, limit=50)
        assert (
            len(read) == got["unread"]
            and sum(m["trust"] == "owner_verified" for m in read) == got["from_ayman"]
        )
        assert (
            await c.get("/v1/inbox/peek", headers=as_("bob"))
        ).json() == got  # nothing was marked read
        assert "secretword" not in str(got)
