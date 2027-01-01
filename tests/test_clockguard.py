"""The clock jumped (hub/clockguard.py, phase 5 J5): for a day nothing is deleted, archived or expired, said once."""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import AsyncIterator
from types import SimpleNamespace

import pytest

from hub import clockguard
from hub.config import Settings
from hub.db import migrate
from hub.db.conn import Database

SLEEP = asyncio.sleep
DAY, YEAR = 86400.0, 365 * 86400.0


class Clocks:
    def __init__(self) -> None:
        self.wall, self.up = 1_800_000_000.0, 5_000.0

    def pass_time(self, seconds: float) -> None:  # the Mac's sleep too: both count it
        self.wall, self.up = self.wall + seconds, self.up + seconds


@pytest.fixture
async def db(tmp_path) -> AsyncIterator[Database]:
    d = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(d)
    await migrate.seed(d)
    async with d.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at)"
            " VALUES ('ayman','human','permanent','owner','2026-01-01T00:00:00.000Z')"
        )
    yield d
    await d.close()


def guard(db: Database, clocks: Clocks, boot: str = "one") -> clockguard.Guard:
    return clockguard.Guard(db, wall=lambda: clocks.wall, mono=lambda: clocks.up, boot=boot)


async def notices(db: Database) -> list[str]:
    rows = await db.fetchall("SELECT body FROM messages WHERE body LIKE '%clock%'")
    return [r["body"] for r in rows]


async def test_time_that_passes_and_a_mac_that_sleeps_hold_nothing(db):
    clocks = Clocks()
    g = guard(db, clocks)
    assert await g.holds() is False
    for seconds in (60, 3 * DAY, 500):
        clocks.pass_time(seconds)
        assert await g.holds() is False
    clocks.wall += 500  # under the limit: a clock that was a little off
    assert await g.holds() is False and await notices(db) == []


@pytest.mark.parametrize("jump", [YEAR, -YEAR, 3600.0])
async def test_a_jump_holds_for_a_day_of_real_time_and_is_said_once(db, jump):
    clocks = Clocks()
    g = guard(db, clocks)
    await g.holds()
    clocks.wall += jump
    assert await g.holds() is True
    clocks.pass_time(DAY - 60)
    assert await g.holds() is True
    assert (
        len(await notices(db)) == 1 and "For 24 hours nothing is deleted" in (await notices(db))[0]
    )
    clocks.pass_time(120)
    assert await g.holds() is False


async def test_a_restart_keeps_the_hold_and_a_jump_while_the_hub_was_down_is_seen(db):
    clocks = Clocks()
    await guard(db, clocks).holds()
    clocks.pass_time(600)  # the hub is down
    clocks.wall += YEAR
    assert await guard(db, clocks).holds() is True
    clocks.pass_time(3600)
    assert await guard(db, clocks, boot="two").holds() is True  # still held after the Mac restarted
    assert len(await notices(db)) == 1


async def test_another_boot_says_nothing_about_a_jump(db):
    clocks = Clocks()
    await guard(db, clocks).holds()
    clocks.wall += 10 * DAY  # the Mac was off
    clocks.up = 100.0
    assert await guard(db, clocks, boot="two").holds() is False


async def test_the_owner_can_say_the_time_is_right(db):
    clocks = Clocks()
    g = guard(db, clocks)
    await g.holds()
    assert await clockguard.lift(db) is False
    clocks.wall += YEAR
    assert await g.holds() is True
    assert await clockguard.lift(db) is True
    assert await g.holds() is False  # the running hub sees it at its next pass


async def test_outside_a_hub_nothing_is_held():
    assert await clockguard.holds() is False


# each loop that takes things away by their age: (module, the step that does it, the loop itself)
LOOPS = [
    ("hub.console.retention", "run", lambda m, s: m.retention_loop(s, 0.01)),
    ("hub.delivery.reaper", "reap_once", lambda m, s: m.run_forever(None, None, None, 0.01)),
    ("hub.oauth.families", "sweep", lambda m, s: m.loop(None, None)),
    ("hub.teams.ask_owner", "sweep", lambda m, s: m.loop(None, s)),
]


@pytest.mark.parametrize("module,step,loop", LOOPS, ids=[x[0] for x in LOOPS])
@pytest.mark.parametrize("held", [True, False])
async def test_a_loop_that_takes_things_away_asks_first(tmp_path, monkeypatch, module, step, loop, held):  # fmt: skip
    mod, ran = importlib.import_module(module), []

    async def took(*a, **k):
        ran.append(1)
        return {}

    async def holds() -> bool:
        return held

    async def fast(delay: float, *a) -> None:
        await SLEEP(0.01)

    monkeypatch.setattr(mod, step, took)
    monkeypatch.setattr(clockguard, "holds", holds)
    monkeypatch.setattr(asyncio, "sleep", fast)
    settings = Settings(_env_file=None, db_path=str(tmp_path / "hub.db"))  # type: ignore[call-arg]
    task = asyncio.create_task(loop(mod, SimpleNamespace(db=None, settings=settings)))
    await SLEEP(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bool(ran) is not held
