"""300 random schedules: agents die, answer late, try twice and come back; the hub restarts; he acts; two items become one."""

from __future__ import annotations

import random
from collections import Counter
from datetime import timedelta

import pytest

from hub.db.conn import Database
from hub.items import store
from hub.owners.service import MAX_OWNERS
from hub.rooms.errors import HubError
from tests.owners.conftest import AGENTS, MIN, WORD, Desk, ctx

CHUNKS, PER_CHUNK = 10, 30
STUCK = 80 * MIN


async def one_schedule(desk: Desk, rng: random.Random, n: int, granted: Counter) -> None:
    async with desk.w.db.write() as c:
        await c.execute("DELETE FROM item_outages")
    aliases = (("gmail", f"g{n}"), ("message_id", f"<m{n}@x.test>"))
    items = [
        await desk.item(aliases=(a,), severity=rng.choice(["critical", "ordinary"]))
        for a in aliases[: rng.choice([1, 1, 2])]
    ]
    began = desk.now
    dead = {a for a in AGENTS if rng.random() < 0.3}
    told: dict[tuple[str, str, int], str] = {}  # what an agent holds: (agent, item, turn) -> token
    known: set[tuple[str, str, int]] = set()  # every turn anybody was ever given, also old ones
    owners = desk.owners

    async def attempt(coro):
        try:
            return await coro
        except HubError as e:
            assert e.status_code == 409, e.detail
            return None

    async def act(who: str, item: str, turn: int) -> None:
        token = told.get((who, item, turn), "old")
        me, owners = ctx(who), desk.owners
        what = rng.random()
        if (who, item, turn) not in told and rng.random() < 0.6:
            what = 0.0  # mostly in the order that makes sense: accept first
        if what < 0.1:
            got = await attempt(owners.accept(me, item, turn, desk.now))
            if got:
                assert (who, item, turn) not in told, "a turn is accepted once"
                told[who, item, turn] = got["token"]
        elif what < 0.6:
            to = rng.choice(["pat@client.test", "Pat <PAT@client.test>", "sam@client.test"])
            if await attempt(owners.claim_action(me, item, turn, token, "send_mail", to, desk.now)):
                r = await desk.w.db.fetchone(
                    "SELECT item_id FROM item_turns WHERE asked_as=?", (f"{item}:{turn}",)
                )
                assert r is not None
                granted[r["item_id"], "sam" if "sam" in to else "pat"] += 1
        elif what < 0.85:
            await attempt(owners.finish(me, item, turn, token, "done", desk.now))
        elif what < 0.95:
            await attempt(owners.refuse(me, item, turn, desk.now, token))
        else:
            dead.symmetric_difference_update({who})
            await desk.beat(who)

    while desk.now - began <= STUCK + 5 * MIN:
        desk.now += timedelta(seconds=rng.choice([30, 60, 150, 299, 300]))
        if rng.random() < 0.1:
            desk.restart()
        if rng.random() > 0.15:  # sometimes the clock is held up
            await owners.tick(desk.now, await owners.known_down(desk.now))
        if len(items) == 2 and rng.random() < 0.1:
            await desk.item(aliases=aliases, assign=False)  # the hub reads both ids: one mail
            items.pop()
        if rng.random() < 0.01:
            await attempt(owners.owner_acted(items[0], desk.now))
        rows = await desk.w.db.fetchall(
            "SELECT asked_as, agent_id FROM item_turns WHERE ended_at IS NULL"
        )
        for r in rows:
            item, _, turn = r["asked_as"].rpartition(":")
            known.add((r["agent_id"], item, int(turn)))
        for who, item, turn in sorted(known):
            if who not in dead and rng.random() < 0.4:
                await act(who, item, turn)
        await holds(desk, began)


async def holds(desk: Desk, began) -> None:
    two = await desk.w.db.fetchall(
        "SELECT item_id FROM item_turns WHERE ended_at IS NULL GROUP BY item_id HAVING COUNT(*) > 1"
    )
    assert not two, "two live owners"
    if desk.now - began > STUCK:
        open_ = await desk.w.db.fetchall("SELECT 1 FROM items WHERE state IN ('assigned','owned')")
        assert not open_, "an item is stuck"


@pytest.mark.parametrize("chunk", range(CHUNKS))
async def test_random_schedules(desk, chunk):
    rng = random.Random(chunk)
    granted: Counter = Counter()
    for n in range(PER_CHUNK):
        await one_schedule(desk, rng, n, granted)
    await check_the_books(desk.w.db)
    # a claim per act and target; a merge joins two items that each had one
    joined = {r["item_id"] for r in await merged(desk.w.db)}
    assert granted and all(n <= (2 if k[0] in joined else 1) for k, n in granted.items())
    assert not any(WORD in s for s in await desk.said_to())


async def merged(db: Database):
    return await db.fetchall(
        "SELECT item_id, at FROM item_changes WHERE json_extract(what,'$.merged') IS NOT NULL"
    )


async def check_the_books(db: Database) -> None:
    joined = {r["item_id"] for r in await merged(db)}
    turns = await db.fetchall("SELECT * FROM item_turns ORDER BY item_id, turn")
    asked = Counter(r["item_id"] for r in turns if not r["result"].startswith("skipped"))
    assert max(asked.values()) == MAX_OWNERS or joined
    assert all(n <= MAX_OWNERS for item, n in asked.items() if item not in joined)
    last: dict[str, str] = {}
    for r in turns:  # no two owners at one time
        if r["result"].startswith("skipped") or r["item_id"] in joined:
            continue
        assert last.get(r["item_id"], "") <= r["given_at"]
        last[r["item_id"]] = r["ended_at"]
    # Ayman hears of an item once: its result, or that nobody took it
    for r in await db.fetchall("SELECT id, outcome FROM items WHERE kind != 'system'"):
        n = await db.fetchone(
            "SELECT COUNT(*) AS n FROM item_outbox WHERE item_id=? AND purpose IN ('result','handover')",
            (r["id"],),
        )
        if r["id"] not in joined and r["outcome"] != store.OWNER_ACTED:
            assert n is not None and n["n"] == 1, r["outcome"]
