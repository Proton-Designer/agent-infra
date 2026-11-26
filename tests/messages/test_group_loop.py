"""W2-1: top-level @mention loops in a group room (a pair, or a ring of any size) are one chain: the hop breaker and the pair
breaker hold them, for every kind of agent (local, SDK worker, cloud, external), and a person's post reopens it. Part of the
loop caps: only with HUB_COMMS_V2_PAIR_LIMIT set."""

from __future__ import annotations

import pytest

from hub.limits import manager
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
