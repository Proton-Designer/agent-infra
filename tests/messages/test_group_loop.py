"""W2-1: top-level @mention loops in a group room (a pair, or a ring of any size) are one chain: the hop breaker and the pair
breaker hold them, for every kind of agent (local, SDK worker, cloud, external), and a person's post reopens it. Part of the
loop caps: only with HUB_COMMS_V2_PAIR_LIMIT set."""

from __future__ import annotations

from typing import Any, cast

import pytest

from hub.auth.deps import AuthContext
from hub.limits import manager
from hub.messages import service as messages
from hub.rooms.errors import HubError
from tests.hubtest import as_, hub


@pytest.fixture(autouse=True)
def caps_on(monkeypatch):
    monkeypatch.setattr(
        manager, "PAIR_LIMIT", 20
    )  # above the hop limit: the hop breaker is what stops these


async def room(c, *members) -> str:
    r = await c.post(
        "/v1/rooms", json={"name": "g", "members": list(members)}, headers=as_("ayman")
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def post(c, rid, who, *mentions, **kw):
    return await c.post(
        f"/v1/rooms/{rid}/messages",
        json={"body": "x", "mentions": list(mentions), **kw},
        headers=as_(who),
    )


async def volley(c, rid, a, b, n=12):
    """a and b @mention each other, top level, n times: (hops accepted, how many were refused)."""
    hops, refused = [], 0
    for i in range(n):
        who, other = (a, b) if i % 2 == 0 else (b, a)
        r = await post(c, rid, who, other)
        if r.status_code == 201:
            hops.append(r.json()["hop"])
        else:
            assert r.status_code == 409, r.text
            refused += 1
    return hops, refused


@pytest.mark.parametrize(
    "a,b", [("alice", "bob"), ("carol", "dave"), ("alice", "pub"), ("alice", "spectre")]
)
async def test_mention_ping_pong_is_blocked_at_the_limit_for_every_kind(tmp_path, a, b):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, a, b)
        hops, refused = await volley(c, rid, a, b)
        assert hops == [0, 1, 2, 3, 4, 5] and refused == 6, (hops, refused)
        assert (await post(c, rid, a, b)).status_code == 409  # it stays shut, either way round
        assert (await post(c, rid, b, a)).status_code == 409
        said = await db.fetchall(
            "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND body LIKE '%@mentioning%'"
        )
        assert len(said) == 1  # told once
        chain = await db.fetchall(
            "SELECT id, chain_id, caused_by FROM messages WHERE room_id=? AND sender_id != 'system' ORDER BY seq",
            (rid,),
        )
        assert {r["chain_id"] for r in chain} == {chain[0]["id"]}
        assert [r["caused_by"] for r in chain[1:]] == [
            r["id"] for r in chain[:-1]
        ]  # each answers the mention before it
        assert (await post(c, rid, "ayman", a)).status_code == 201  # a person reopens
        hops, _ = await volley(c, rid, a, b, 3)
        assert hops == [0, 1, 2], hops


async def test_the_pair_breaker_counts_mentions_too(tmp_path, monkeypatch):
    async with hub(tmp_path) as (c, db):
        monkeypatch.setattr(manager, "PAIR_LIMIT", 4)
        rid = await room(c, "alice", "bob")
        got = []
        for i in range(8):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            r = await post(c, rid, who, other)
            got.append(r.status_code if r.status_code == 201 else r.json()["detail"]["code"])
        assert got == [201] * 4 + ["pair_limit"] * 4, got


async def test_a_thread_cannot_be_used_to_start_the_count_again(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        hops = []
        for i in range(10):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            # every other message opens a fresh thread under its own earlier post
            kw = {}
            if i % 3 == 2:
                top = await db.fetchone(
                    "SELECT id FROM messages WHERE room_id=? AND sender_id=? ORDER BY seq LIMIT 1",
                    (rid, who),
                )
                assert top is not None
                kw = {"thread_root": top["id"]}
            r = await post(c, rid, who, other, **kw)
            hops.append(r.json().get("hop") if r.status_code == 201 else "no")
        assert hops == [0, 1, 2, 3, 4, 5, "no", "no", "no", "no"], hops


async def test_unrelated_posts_stay_at_hop_zero_and_silence_ends_the_chain(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob", "carol")
        for _ in range(8):  # announcements and one-way mentions are not a loop
            assert (await post(c, rid, "alice")).json()["hop"] == 0
            assert (await post(c, rid, "alice", "bob")).json()["hop"] == 0
        assert (await post(c, rid, "carol", "bob")).json()["hop"] == 0  # bob never mentioned carol
        assert (await post(c, rid, "bob", "alice")).json()["hop"] == 1
        async with db.write() as conn:
            await conn.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z'")
        assert (await post(c, rid, "alice", "bob")).json()["hop"] == 0  # outside the idle window


@pytest.mark.parametrize(
    "ring", [("alice", "bob", "carol"), ("alice", "bob", "carol", "dave")], ids=["3", "4"]
)
async def test_a_ring_of_mentions_is_one_chain_and_is_stopped_at_the_limit(tmp_path, ring):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, *ring)
        got = []
        for i in range(12):
            who, nxt = ring[i % len(ring)], ring[(i + 1) % len(ring)]
            r = await post(c, rid, who, nxt)
            got.append(r.json()["hop"] if r.status_code == 201 else "no")
            if r.status_code != 201:
                assert r.status_code == 409, r.text
                break
        assert got == [0, 1, 2, 3, 4, 5, "no"], got
        for who in ring:  # whoever holds a turn in it, towards whoever: nobody carries it on
            for other in ring:
                if other != who:
                    assert (await post(c, rid, who, other)).status_code == 409, (who, other)
        assert (await post(c, rid, "ayman", ring[0])).status_code == 201
        assert (await post(c, rid, ring[0], ring[1])).json()["hop"] == 0


async def test_without_the_loop_caps_a_group_room_behaves_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 0)  # the default
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        hops, refused = await volley(c, rid, "alice", "bob")
        assert hops == [0] * 12 and refused == 0
        assert (
            await db.fetchone(
                "SELECT 1 FROM messages WHERE room_id=? AND caused_by IS NOT NULL", (rid,)
            )
            is None
        )


class Free:
    """No rate limit in the way: the loop breakers are what is under test."""

    async def guard_paused(self, *a):
        return None

    async def check_send(self, *a):
        return None

    async def peek_send(self, *a):
        return None


def who(agent: str) -> AuthContext:
    return AuthContext(
        agent,
        "claude_code",
        "local",
        "permanent",
        None,
        frozenset({"hub:read", "hub:send", "hub:tasks"}),
        "t",
    )


async def say(db, rid, sender, to, body="x", **kw):
    limits = cast(Any, Free())
    return await messages.send_message(
        db, who(sender), rid, body, mentions=[to], limits=limits, **kw
    )


async def test_fifty_rounds_of_a_lead_dispatching_to_three_engineers_all_pass(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob", "carol", "dave")  # alice leads
        for n in range(50):
            eng = ("bob", "carol", "dave")[n % 3]
            work = await say(db, rid, "alice", eng, f"task {n}", kind="task", task=True)
            assert work["hop"] == 0, n
            ack = await say(db, rid, eng, "alice", "on it")
            done = await say(db, rid, eng, "alice", "done, see the task", kind="status")
            assert max(ack["hop"], done["hop"]) < 6, (n, ack, done)


async def test_directive_and_report_messages_of_the_hub_start_and_close_their_chain(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        for n in range(20):
            ask = await say(
                db, rid, "alice", "bob", f"ask {n}", data={"kind": "ask"}, from_hub=True
            )
            rep = await say(
                db, rid, "bob", "alice", f"report {n}", data={"kind": "report"}, from_hub=True
            )
            assert (ask["hop"], rep["hop"]) == (0, 0), n


@pytest.mark.parametrize(
    "ring", [("alice", "bob", "carol"), ("alice", "bob", "carol", "dave")], ids=["3", "4"]
)
async def test_a_ring_of_chatter_is_still_stopped_after_real_work_in_the_room(tmp_path, ring):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, *ring)
        await say(db, rid, ring[0], ring[1], "task", kind="task", task=True)
        got = []
        with pytest.raises(HubError):
            for i in range(12):
                got.append(
                    (await say(db, rid, ring[i % len(ring)], ring[(i + 1) % len(ring)]))["hop"]
                )
        assert got == [0, 1, 2, 3, 4, 5], got


async def test_nobody_but_the_hub_can_claim_the_anchoring_kinds(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        for kind in ("ask", "report", "decision", "event", "directive"):
            r = await post(c, rid, "alice", "bob", data={"kind": kind})
            assert r.status_code == 422, kind
