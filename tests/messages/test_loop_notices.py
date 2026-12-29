"""The loop breaker's notices to Ayman: one line per group of agents and day, which says who, where and how often."""

from __future__ import annotations

import json

import pytest

from hub.limits import manager
from hub.messages import service as messages
from tests.hubtest import as_, hub
from tests.limits.test_limits import _send

pytestmark = pytest.mark.asyncio


async def _mkroom(c, name="one"):
    body = {"name": name, "members": ["bob", "carol", "ayman"]}
    return (await c.post("/v1/rooms", json=body, headers=as_("alice"))).json()["id"]


async def notices(db):
    return [
        r["body"]
        for r in await db.fetchall(
            "SELECT body FROM messages WHERE room_id='dm:ayman:system' AND body LIKE 'Loop breaker%' ORDER BY seq"
        )
    ]


async def loop(c, room: str, pair=("alice", "bob"), **kw) -> None:
    """A thread in which two agents answer each other until the hub stops them, and one more try."""
    top = (await _send(c, room, "ayman", "start")).json()["id"]
    refused = 0
    for i in range(20):
        refused += (await _send(c, room, pair[i % 2], f"m{i}", thread_root=top)).status_code == 409
        if refused == 2:
            return
    raise AssertionError("never stopped")


@pytest.fixture(params=["hop", "pair"])
def breaker(request, monkeypatch):
    if request.param == "pair":
        monkeypatch.setattr(manager, "PAIR_LIMIT", 3)


async def test_one_pair_stopped_in_several_places_in_a_day_is_one_line_that_counts(tmp_path, breaker):  # fmt: skip
    async with hub(tmp_path) as (c, db):
        here, there = await _mkroom(c), await _mkroom(c, "two")
        await loop(c, here)
        [first] = await notices(db)
        assert "alice" in first and "bob" in first and "again" not in first
        await loop(c, here)
        await loop(c, there)
        [line] = await notices(db)
        assert "again today: 2 times (in one, two)" in line and line.startswith(first)


async def test_another_pair_is_a_line_of_its_own(tmp_path, breaker):
    async with hub(tmp_path) as (c, db):
        room = await _mkroom(c)
        await loop(c, room)
        await loop(c, room, ("alice", "carol"))
        assert len(await notices(db)) == 2


async def test_the_next_day_is_a_new_line_but_not_for_what_was_told(tmp_path, breaker):
    async with hub(tmp_path) as (c, db):
        room = await _mkroom(c)
        top = (await _send(c, room, "ayman", "start")).json()["id"]
        for i in range(10):
            await _send(c, room, ("alice", "bob")[i % 2], f"m{i}", thread_root=top)
        async with db.write() as w:
            await w.execute("UPDATE messages SET created_at='2026-01-02T00:00:00.000Z' WHERE room_id='dm:ayman:system'")  # fmt: skip
        assert (await _send(c, room, "alice", "still", thread_root=top)).status_code == 409
        assert (await _send(c, room, "bob", "still", thread_root=top)).status_code == 409
        assert len(await notices(db)) == 1  # the same stopped exchange: told already
        await loop(c, room)
        assert len(await notices(db)) == 2


async def test_a_mention_loop_counts_too_and_a_long_day_keeps_the_line_short(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 30)
    monkeypatch.setattr(messages, "HOP_LIMIT", 4)
    async with hub(tmp_path) as (c, db):
        room = await _mkroom(c)
        for _ in range(6):
            assert (await _send(c, room, "ayman", "go on")).status_code == 201
            for i in range(7):
                who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
                await _send(c, room, who, f"@{other} m{i}", mentions=[other])
        [line] = await notices(db)
        assert "@mentioning" in line and "again today: 5 times" in line and len(line) < 400
        row = await db.fetchone("SELECT data FROM messages WHERE body=?", (line,))
        assert row is not None
        data = json.loads(row["data"])
        assert data["alert"] == "hop_limit" and data["agents"] == "alice,bob"
