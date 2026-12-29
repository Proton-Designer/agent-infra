"""Reviewer 2, item 21: budget and failure logic of the ntfy dead-man push (the code findings-G wants to reuse)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from hub.items.push import PushError, Unreachable
from hub.items.sender import QUIET_ID, QUIET_TEXT
from tests.items.conftest import FakePush, World, local


@dataclass
class Counting(FakePush):
    quiet: list = field(default_factory=list)
    lose_answers: bool = False
    refuse: str | None = None

    async def send(self, push_id, text, at, critical):
        if push_id == QUIET_ID:
            self.quiet.append(self.now)
            if self.refuse:
                raise PushError(self.refuse)
        await super().send(push_id, text, at, critical)
        if push_id == QUIET_ID and self.lose_answers:
            raise Unreachable("http_error")


async def world(db) -> World:
    w = World(db, Counting(local(10)), local(10))
    await w.watch("calendar", "mail")
    return w


async def ticks(w, minutes: int) -> None:
    """At the live pace: the sender ticks every 30 s (World.run slows down to 5 min when idle)."""
    for _ in range(minutes * 2):
        await w.step()
        w.now += timedelta(seconds=30)


async def test_budget_when_all_is_well(db):
    w = await world(db)
    await w.run(local(10) + timedelta(hours=24))
    print("REV21 moves in 24 h, all well:", len(w.push.quiet))
    assert len(w.push.quiet) <= 80


async def test_lost_answers_do_not_burn_the_daily_budget(db):
    """ntfy took the message, its answer is late (slow line): the move is not recorded, so it is sent again at every tick."""
    w = await world(db)
    w.push.lose_answers = True
    await ticks(w, 180)
    n = len(w.push.quiet)
    print("REV21 messages in 3 h with answers lost:", n)
    assert n <= 20


async def test_quota_refusal_backs_off_and_is_not_reported_as_a_dead_mini(db):
    w = await world(db)
    await w.run(local(11))
    before = len(w.push.quiet)
    w.push.refuse = "http_429"  # the day's messages are used up, by this hub or anything else behind the same address
    await ticks(w, 120)
    tries = len(w.push.quiet) - before
    told = [t for _, _, t in w.push.phone]
    print("REV21 tries in 2 h after a 429:", tries, "| his phone:", told)
    assert tries <= 24, tries
    assert QUIET_TEXT not in told


async def test_he_hears_that_it_is_over(db):
    w = await world(db)
    await w.run(local(11))
    w.mini = False
    await w.run(local(13))
    w.mini = True
    await w.run(local(15))
    told = [t for _, _, t in w.push.phone]
    lines = [r["body"] for r in await w.db.fetchall("SELECT body FROM messages ORDER BY seq")]
    print("REV21 phone:", told, "| lines on the hub:", lines)
    assert len(told) >= 2, "one alarm and never an all-clear"
