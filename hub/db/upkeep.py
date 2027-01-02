"""Small upkeep of hub.db: the numbers its planner goes by, and the counted refusals.

`PRAGMA optimize` lets SQLite look at how full the tables are (a few rows of each index, 10 ms on the live size), so that it starts
a join at the small table: without those numbers it read all of audit_log for the 2,400 cards. It runs a few minutes after a start
and then once a day. Nothing is deleted or rewritten here."""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import time
from collections.abc import Callable

from hub import alive
from hub.auth.denials import Denials
from hub.db.conn import Database

log = logging.getLogger("hub.db.upkeep")

EVERY_S = 60.0
FIRST_S = 300.0  # not in the busy first minutes of a start
DAY_S = 24 * 3600.0
# everything a plain `PRAGMA optimize` does, for all tables and not only those this connection has read from. Before SQLite 3.46
# (Ubuntu 24.04 has 3.45) there is no "all tables": ANALYZE looks at each, and the limit keeps it to a few rows of each index there too
OPTIMIZE = ("PRAGMA optimize=0x1fffe",)
OLDER = ("PRAGMA analysis_limit=1000", "ANALYZE", "PRAGMA analysis_limit=0")


def statements(version: tuple[int, ...] = sqlite3.sqlite_version_info) -> tuple[str, ...]:
    return OPTIMIZE if version >= (3, 46, 0) else OLDER


async def optimize(db: Database) -> None:
    began = time.monotonic()
    async with db.write() as c:
        for sql in statements():
            await c.execute(sql)
    log.info("the planner's numbers are fresh", extra={"ms": round((time.monotonic() - began) * 1000)})  # fmt: skip


async def settle(db: Database, denials: Denials, every: bool = False) -> None:
    taken = denials.take(every)
    if not taken:  # no write turn for nothing
        return
    try:
        async with db.write() as c:
            await denials.write(c, taken)
    except BaseException:
        denials.give_back(taken)
        raise


async def loop(db: Database, denials: Denials, clock: Callable[[], float] = time.monotonic) -> None:
    due = clock() + FIRST_S
    while True:
        await asyncio.sleep(EVERY_S)
        try:
            await settle(db, denials)
            if clock() >= due:
                await optimize(db)
                due = clock() + DAY_S
            alive.beat()
        except Exception as e:  # noqa: BLE001  the next pass tries again
            log.error("upkeep of the database: %s", type(e).__name__)
