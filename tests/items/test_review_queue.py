"""Defects found in review, each as the case that showed it: notices lost or doubled around an outage, and a crash at every point
of a day."""

from __future__ import annotations

import shutil
import sqlite3
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta

import pytest

from hub.db.conn import Database
from hub.items import store
from hub.items.sender import QUIET_ID
from tests.items.conftest import Crash, Ev, FakePush, World, flight, local
from tests.items.test_sender import mail_item, put, said, set_mode

MIN = timedelta(minutes=1)


async def test_push_service_unreachable_overnight_the_reminder_still_comes(world):
    world.push.down = True
    world.events.append(Ev("e", local(9, day=11), critical=True))
    await world.run(local(20))
    world.push.down = False
    await world.run(local(10, day=11))
    assert [t for t, _ in world.told()] == [local(8, day=11), local(8, 45, day=11)]


async def test_push_service_back_just_after_the_reminder_was_due_it_comes_late_not_never(world):
    world.push.down = True
    world.events.append(Ev("e", local(9, day=11), critical=True))
    await world.run(local(8, 5, day=11))
    world.push.down = False
    await world.run(local(10, day=11))
    first, second = (t for t, _ in world.told())
    assert local(8, 5, day=11) <= first <= local(8, 15, day=11)
    assert second == local(8, 45, day=11)


async def test_a_change_while_its_push_is_under_way_is_withdrawn_by_the_same_pass(world):
    """Not by the next one: the Mini may be off by then."""
    world.events.append(Ev("e", local(15), critical=True))
    real = world.push.send

    async def slow(push_id, text, at, critical):
        await real(push_id, text, at, critical)
        if push_id != QUIET_ID:
            async with world.db.write() as c:
                async with c.execute("SELECT id FROM items WHERE kind='calendar'") as cur:
                    (row,) = await cur.fetchall()
                await store.owner_acted(c, row["id"], world.now)

    world.push.send = slow
    await world.step()
    assert len(world.push.sends) == 1 and set(world.push.held) == {QUIET_ID}


async def test_what_arrived_while_the_mini_was_off_counts_as_said(world):
    """The first thing the hub does when it is back is to store a move: the reminder that went out stays `sent`."""
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(13, 50))
    world.push.advance(local(14, 5))
    world.now = local(14, 5)
    world.events[0].start = local(17)
    await world._calendar()
    old = {r["slot"]: r["state"] for r in await world.rows() if r["revision"] == 1}
    assert old == {"60": "sent", "15": "canceled"}


async def test_back_after_hours_a_collector_gets_its_ten_minutes(world):
    await world.run(local(11))
    world.now = local(16)
    await world.sender.tick(world.now)  # before any collector has had a turn
    assert "alarm" not in [r["purpose"] for r in await world.rows()]
    world.now = local(16, 4)
    await world.sender.tick(world.now)
    world.now = local(16, 8)
    await world.sender.tick(world.now)
    world.now = local(16, 11)
    await world.sender.tick(world.now)
    assert [r["purpose"] for r in await world.rows()] == ["alarm", "alarm"]


async def test_off_and_on_while_the_push_service_is_away_no_push_twice(world):
    """It still holds the reminder nobody could withdraw, and sends it; the hub must not send it again."""
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(13))
    world.push.down = True
    await set_mode(world, "off")
    await world.run(local(13, 10))
    await set_mode(world, "on")

    async def dies(_now):
        raise Crash

    world.sender.drain = dies  # switched on again, and gone before it could ask
    await world.step()
    world.mini, world.push.down = False, False
    await world.run(local(14, 5))
    world.mini = True
    await world.run(local(16))
    assert [t for t, _ in world.told()] == [local(14), local(14, 45)]


async def test_a_calendar_added_later_brings_no_news_with_its_first_pass(world):
    await world.run(local(12))
    async with world.db.write() as c:
        await store.collector_on(c, "calendar:two", world.now)
    world.now += MIN
    async with world.db.write() as c:
        got = await store.upsert(c, Ev("n", local(12, 20)).seen(), world.now)
        await world.sender.plan(c, got, world.now)
        await store.collector_ok(c, "calendar:two", world.now)
    world.calendar_ok = False
    await world.run(local(12, 9))
    assert world.told() == []


async def test_the_alarm_of_a_collector_switched_off_meanwhile_is_dropped(world):
    await world.run(local(1, day=11))
    world.mail_ok = False
    await world.run(local(1, 20, day=11))  # raised, and waits for 7:00
    async with world.db.write() as c:
        await store.collector_off(c, "mail")
    await world.run(local(9, day=11))
    assert world.told() == []


async def test_a_notice_the_database_refuses_is_an_error_not_a_loss(world):
    item_id = await mail_item(world)
    bad = replace(said("x", world.now), cls="push")  # type: ignore[arg-type]
    with pytest.raises(sqlite3.IntegrityError):
        await put(world, item_id, bad)


async def test_no_transaction_is_open_during_a_push_call(world):
    """The hub shares one connection: a push of 10 s inside a write would stall every read."""
    real = {n: getattr(world.push, n) for n in ("send", "cancel", "find")}
    called = set()

    def outside(name):
        async def call(*args):
            assert world.db._txn is None and not world.db._write_lock.locked()
            called.add(name)
            return await real[name](*args)

        return call

    for name in real:
        setattr(world.push, name, outside(name))
    world.events.append(Ev("e", local(15), critical=True))
    world.push.answer_lost = True
    await world.run(local(12))
    world.events[0].start = local(16)
    await world.run(local(12, 10))
    assert called == {"send", "cancel", "find"} and len(world.told()) == 1
    assert QUIET_ID in world.push.held


# ---- a crash at every point
class Points:
    """Counts every step at which the process can die (before a transaction, before and after its commit, before and after a
    call to the push service) and dies at one of them."""

    def __init__(self, world: World, die_at: int) -> None:
        self.n, self.die_at = 0, die_at
        write = world.db.write

        @asynccontextmanager
        async def dying_write():
            self.pass_()
            async with write() as c:
                yield c
                self.pass_()
            self.pass_()

        world.db.write = dying_write  # type: ignore[method-assign]
        for name in ("send", "cancel", "find"):
            setattr(world.push, name, self._call(getattr(world.push, name)))

    def pass_(self) -> None:
        self.n += 1
        if self.n == self.die_at:
            raise Crash

    def _call(self, real):
        async def call(*args):
            self.pass_()
            got = await real(*args)
            self.pass_()
            return got

        return call


async def _a_day(db: Database, die_at: int) -> tuple[int, list, list]:
    """A call appears, moves and is reminded of; another is cancelled; a gate changes. Returns the points passed, what the phone
    showed and what the queue says."""
    now = local(10)
    w = World(db, FakePush(now), now)
    await w.watch()
    points = Points(w, die_at)
    plane = local(18)
    todo = {
        local(10, 1): lambda: w.events.append(Ev("a", local(15), critical=True)),
        local(10, 2): lambda: w.events.append(Ev("b", local(11, 30), critical=True, title="b")),
        local(10, 4): lambda: setattr(w.events[0], "start", local(11, 20)),
        local(10, 5): lambda: w.mail.append((w.now, flight(w.now, "C40", start=plane))),
        local(10, 6): lambda: w.mail.append((w.now, flight(w.now, "C42"))),
        local(10, 40): lambda: w.events.pop(),
    }
    for minute in (*range(8), 20, 21, 30, 31, 40, 41, 42, 65, 66, 75, 76, 90, 91):
        w.now = local(10) + minute * MIN
        todo.get(w.now, lambda: None)()
        await w.step()  # after a crash: a new process, a minute later
    await w.one_line_per_push()
    return points.n, w.told(), [dict(r) for r in await w.rows()]


@pytest.mark.parametrize("part", range(2))
async def test_a_crash_at_any_point_of_a_day(db, tmp_path, part):
    """Whatever the point: the phone shows the same notices as without a crash, each once. All 450 points were run once; every
    13th is run here."""
    async with db.write() as c:
        await c.execute("SELECT 1")
    await db.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    async def day(die_at: int):
        path = tmp_path / f"day{die_at}.db"
        shutil.copy(tmp_path / "hub.db", path)
        one = await Database.open(str(path))
        try:
            return await _a_day(one, die_at)
        finally:
            await one.close()

    total, expected, _ = await day(0)
    assert len(expected) == 6 and total > 100
    for die_at in range(1 + 13 * part, total + 1, 26):
        passed, told, rows = await day(die_at)
        assert passed >= die_at  # it did die there, and lived on
        assert sorted(x for _, x in told) == sorted(x for _, x in expected), die_at
        for (at, _), (due, _) in zip(
            sorted(told, key=lambda t: t[::-1]),
            sorted(expected, key=lambda t: t[::-1]),
            strict=True,
        ):
            assert abs(at - due) <= 10 * MIN, die_at
        assert not [r for r in rows if r["at_service"] or r["state"] in ("waiting", "sending")]
