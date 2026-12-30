"""TASK-223: the loop limit holds however a message is threaded and for every kind of agent; chains restart after silence; a two-agent
exchange can be capped; expiry posts nothing in rooms; a scoped wait leaves the backlog unread."""

from __future__ import annotations

from hub.delivery.inbox import fetch_inbox
from hub.limits import manager
from hub.messages import service as messages
from hub.rooms.service import dm_room_id
from tests.hubtest import as_, hub


async def dm(c, who, other, body, **kw):
    return await c.post(f"/v1/dm/{other}/messages", json={"body": body, **kw}, headers=as_(who))


async def reopen(c, a, b, who="ayman", status=201):
    """Post into the two agents' OWN room (the person is not a member of it)."""
    r = await c.post(
        f"/v1/rooms/{dm_room_id(a, b)}/messages", json={"body": "go on"}, headers=as_(who)
    )
    assert r.status_code == status, r.text


async def test_only_ayman_may_post_in_two_agents_dm_and_both_hear_him(tmp_path):
    async with hub(tmp_path) as (c, db):
        assert (await dm(c, "alice", "bob", "x")).status_code == 201
        await reopen(c, "alice", "bob", who="carol", status=403)
        await reopen(c, "alice", "bob")
        for who in ("alice", "bob"):
            got = await fetch_inbox(db, who, since=None, room=None, mentions_only=False, limit=50)
            assert "go on" in [m["content"] for m in got]


async def test_ayman_may_react_in_two_agents_dm_and_nobody_else_may(tmp_path):
    async with hub(tmp_path) as (c, db):
        mid = (await dm(c, "alice", "bob", "x")).json()["id"]
        path = f"/v1/messages/{mid}/reactions"
        assert (await c.post(path, json={"emoji": "👍"}, headers=as_("carol"))).status_code in (
            403,
            404,
        )
        r = await c.post(path, json={"emoji": "👍"}, headers=as_("ayman"))
        assert r.status_code == 200 and r.json()["added"], r.text


async def test_answering_under_an_older_message_does_not_start_the_count_again(tmp_path):
    async with hub(tmp_path) as (c, db):
        old = (await dm(c, "alice", "bob", "yesterday")).json()["id"]
        got = []
        for i in range(10):
            who, other = ("bob", "alice") if i % 2 == 0 else ("alice", "bob")
            # every second message replies under the OLD one, which used to give hop 1 for ever
            r = await dm(c, who, other, f"m{i}", **({"thread_root": old} if i % 2 == 0 else {}))
            got.append((r.status_code, r.json().get("hop")))
        assert [h for s, h in got if s == 201] == [1, 2, 3, 4, 5], got
        assert all(s == 409 for s, _ in got[5:])
        assert (
            await dm(c, "ayman", "bob", "carry on")
        ).status_code == 201  # another room: resets nothing here
        assert (await dm(c, "alice", "bob", "x")).status_code == 409
        await reopen(c, "alice", "bob")
        # both ways of talking work again, including under the old message that was blocked
        assert (await dm(c, "alice", "bob", "x", thread_root=old)).json()["hop"] == 0
        assert (await dm(c, "bob", "alice", "y", thread_root=old)).json()["hop"] == 1
        assert (await dm(c, "alice", "bob", "z")).json()["hop"] == 2


async def test_the_limit_holds_for_every_kind_of_agent(tmp_path):
    async with hub(tmp_path) as (c, db):
        for kind, tier in (
            ("claude_app", "public"),
            ("chatgpt", "public"),
            ("claude_code", "local"),
            ("spectre", "external"),
        ):
            assert messages._is_agent(kind, tier), kind
        assert not messages._is_agent("human", "owner") and not messages._is_agent(
            "system", "owner"
        )
        assert not messages._is_agent("claude_code", "owner")


async def test_with_chains_on_a_new_message_after_a_long_silence_starts_a_new_chain(
    tmp_path, monkeypatch
):
    async with hub(tmp_path) as (c, db):

        async def volley():
            return [
                (await dm(c, w, o, "x")).json().get("hop")
                for w, o in (("alice", "bob"), ("bob", "alice")) * 2
            ]

        assert await volley() == [0, 1, 2, 3]
        async with db.write() as conn:
            await conn.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z'")
        assert (await dm(c, "alice", "bob", "x")).json()["hop"] == 4  # off by default: as before
        async with db.write() as conn:
            await conn.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z'")
        monkeypatch.setattr(manager, "CHAINS", True)
        assert await volley() == [0, 1, 2, 3]
        chains = await db.fetchall("SELECT chain_id, id FROM messages ORDER BY seq DESC LIMIT 4")
        assert (
            len({r["chain_id"] for r in chains}) == 1 and chains[-1]["chain_id"] == chains[-1]["id"]
        )


async def test_a_two_agent_exchange_can_be_capped_below_the_hop_limit_and_is_said_once(
    tmp_path, monkeypatch
):
    async with hub(tmp_path) as (c, db):
        monkeypatch.setattr(manager, "PAIR_LIMIT", 4)
        got = []
        for i in range(8):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            r = await dm(c, who, other, f"m{i}")
            got.append(r.status_code if r.status_code == 201 else r.json()["detail"]["code"])
        assert got == [201] * 4 + ["pair_limit"] * 4
        # PAIR-LIMIT-PROGRESS D (Ayman, 2026-12-29): a stopped chain takes a break by itself; he is asked and told nothing
        assert not await db.fetchall("SELECT 1 FROM messages WHERE room_id='dm:ayman:system'")
        assert (await dm(c, "ayman", "bob", "go on")).status_code == 201
        assert (await dm(c, "alice", "bob", "x")).status_code == 409
        await reopen(c, "alice", "bob")
        assert (await dm(c, "alice", "bob", "x")).status_code == 201


async def _wait(db, state_cls, who, scoped=True):
    from hub.auth.deps import AuthContext
    from hub.mcp.tools import _read

    ctx = AuthContext(who, "claude_code", "local", "permanent", None, frozenset({"hub:read"}), "t")
    return await _read(state_cls(db), ctx, 50, None, False, True, scoped)


class State:
    def __init__(self, db):
        self.db = db


async def test_a_scoped_wait_returns_only_what_is_for_me_once_and_leaves_the_backlog_unread(
    tmp_path,
):
    async with hub(tmp_path) as (c, db):
        r = await c.post(
            "/v1/rooms",
            json={"name": "r", "members": ["bob", "carol", "ayman"]},
            headers=as_("alice"),
        )
        rid = r.json()["id"]

        async def post(who, body, **kw):
            res = await c.post(
                f"/v1/rooms/{rid}/messages", json={"body": body, **kw}, headers=as_(who)
            )
            assert res.status_code == 201, res.text

        await post("alice", "noise 1")
        await post("alice", "for bob", mentions=["bob"])
        await post("ayman", "from ayman")
        await post("carol", "noise 2")
        assert (await dm(c, "alice", "bob", "dm")).status_code == 201
        got = await _wait(db, State, "bob")
        assert sorted(m["content"] for m in got["messages"]) == ["dm", "for bob", "from ayman"]
        assert (await _wait(db, State, "bob"))[
            "messages"
        ] == []  # not returned again: a wait can block
        left = await fetch_inbox(db, "bob", since=None, room=None, mentions_only=False, limit=50)
        assert [m["content"] for m in left] == [
            "noise 1",
            "for bob",
            "from ayman",
            "noise 2",
        ]  # the DM is read, the room is not
        await post("alice", "later", mentions=["bob"])
        assert [m["content"] for m in (await _wait(db, State, "bob"))["messages"]] == ["later"]


async def test_an_expired_session_leaves_no_line_in_any_room(tmp_path):
    async with hub(tmp_path) as (c, db):
        from hub.delivery import reaper

        before = await db.fetchone("SELECT COUNT(*) n FROM messages WHERE room_id != 'room-ops'")
        r = await c.post("/v1/rooms", json={"name": "r2", "members": ["bob"]}, headers=as_("alice"))
        assert r.status_code == 201
        await reaper._expire_one(db, "bob", None, {"bob"})
        after = await db.fetchone("SELECT COUNT(*) n FROM messages WHERE room_id != 'room-ops'")
        assert after is not None and before is not None and after["n"] == before["n"]
