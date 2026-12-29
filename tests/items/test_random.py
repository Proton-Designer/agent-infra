"""Random days: calls move and vanish while the hub crashes, the Mini goes off and the push service does not answer."""

from __future__ import annotations

import random
from datetime import timedelta

import pytest

from hub.items.sender import QUIET_ID
from tests.items.conftest import Ev, FakePush, World, local

MIN = timedelta(minutes=1)
SEEDS = range(12)


@pytest.mark.parametrize("seed", SEEDS)
async def test_no_push_twice_and_none_lost(db, seed):
    rng = random.Random(seed)
    now = local(8)
    w = World(db, FakePush(now), now)
    await w.watch()
    for i in range(4):
        w.events.append(Ev(f"e{i}", local(11 + 2 * i), title=f"call {i}", critical=i % 2 == 0))
    while w.now < local(17):
        trouble = rng.random()
        if trouble < 0.25:
            w.push.crash = rng.choice(["before", "after"])
        elif trouble < 0.35:
            w.push.answer_lost = True
        elif trouble < 0.45:
            w.push.down = True
        elif trouble < 0.55:
            w.mini = False
        if w.events and rng.random() < 0.3:
            e = rng.choice(w.events)
            if rng.random() < 0.3:
                w.events.remove(e)
            else:
                e.start += rng.choice([-60, 20, 90]) * MIN
        await w.run(w.now + rng.randrange(1, 40) * MIN)
        w.push.down, w.mini = False, True
        await w.run(w.now + rng.randrange(7, 12) * MIN)
        # everything works again: what the push service holds is exactly what is still true
        queued = {r["push_id"] for r in await w.rows() if r["state"] == "scheduled"}
        assert set(w.push.held) - {QUIET_ID} == queued
    await w.run(local(23))
    await w.one_line_per_push()
    # his phone never showed one notice twice, apart from the quiet push
    shown = [p for _, p, _ in w.push.phone if p != QUIET_ID]
    assert len(shown) == len(set(shown))
    rows = {r["push_id"]: r for r in await w.rows()}
    assert set(shown) <= set(rows)
    for push_id, r in rows.items():
        # nothing is left half done, and what the hub calls sent did arrive
        assert r["state"] in ("sent", "canceled", "expired")
        assert (r["state"] != "sent") or push_id in shown or r["class"] == "digest"
        assert r["at_service"] == 0
