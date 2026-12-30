"""Random days: messages arrive while sessions fail, sources break, the process dies and the switches move."""

from __future__ import annotations

import json
import random
from collections import Counter
from datetime import timedelta

import pytest

from tests.sorter.conftest import MIN, House, answer, local

SEEDS = range(12)
POINTS = ["take", "fetch", "sort", "after_sort", "land", "after_land", "done", "after_done"]


@pytest.mark.parametrize("seed", SEEDS)
async def test_nothing_is_lost_and_nothing_lands_twice(house: House, seed: int):
    rng = random.Random(seed)
    await house.source("chat", "imessage")
    house.sorter.say = lambda b: [
        answer(
            c.key,
            verdict=rng.choice(["task", "context", "skip", "unclear"]),
            new_project=f"n{rng.randrange(3)}",
        )
        for c in b.conversations
    ]
    sent: dict[str, str] = {}  # outside id -> source
    n = 0
    while house.now < local(20):
        for _ in range(rng.choice([0, 0, 0, 1, 1, 2, 6])):
            source = rng.choice(["mail", "mail", "chat"])
            n += 1
            await house.arrive(f"m{n}", f"t{rng.randrange(n // 3 + 1)}-{source}", source=source)
            sent[f"m{n}"] = source
        trouble = rng.random()
        if trouble < 0.2:
            house.faults.die = {rng.choice(POINTS)}
        elif trouble < 0.3:
            house.faults.fail = {rng.choice(POINTS)}
        elif trouble < 0.45:
            house.sorter.down = [rng.choice(["limit", "offline", "crash", "timeout", "signed_out"])]
        elif trouble < 0.5 and sent:
            house.sorter.bad.add(rng.choice(list(sent)))
        elif trouble < 0.55 and sent:
            key = rng.choice(list(sent))
            house.sources.texts.pop((sent[key], key), None)
        elif trouble < 0.6:
            house.sources.broken[rng.choice(["mail", "chat"])] = "transient"
        elif trouble < 0.65:
            house.busy = True
        await house.turn(timedelta(seconds=rng.randrange(30, 900)))
        house.sources.broken.clear()
        house.busy = False
        running = await house.rows("SELECT * FROM sort_batches WHERE state='running'")
        assert len(running) <= 1
    house.faults.die, house.faults.fail, house.sorter.down = set(), set(), []
    for _ in range(120):
        await house.turn(31 * MIN)
    queued = await house.queued()
    assert set(queued) == set(sent) and set(queued.values()) <= {"done", "dropped"}
    results = await house.results()
    recorded = Counter(i for r in results for i in json.loads(r["outside_ids"]))
    assert recorded == Counter(k for k, state in queued.items() if state == "done")
    landed = Counter(i for r in await house.landed() for i in json.loads(r["ids"]))
    assert landed == Counter(
        i for r in results if r["verdict"] != "skip" for i in json.loads(r["outside_ids"])
    )
    assert await house.rows("SELECT * FROM sort_batches WHERE state='running'") == []
