"""The hub's look at the keeper (scripts/keeper.sh): it leaves a file at every run, once a minute. While that file is young this loop beats;
when it grows old, the part "keeper" is late on /readyz and the off-site alarm names it. No file = no keeper beside this database."""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from hub import alive

OLD_S = 600
EVERY_S = 60
log = logging.getLogger("hub.keeper")


def runs(db_path: Path, now: float) -> bool:
    try:
        at = (db_path.absolute().parent.parent / "run" / "beats" / "keeper.json").stat().st_mtime
    except FileNotFoundError:
        return True
    return now - at < OLD_S


async def turn(db_path: Path) -> bool:
    return await asyncio.to_thread(runs, db_path, time.time())


async def loop(db_path: Path) -> None:
    while True:
        try:
            if await turn(db_path):
                alive.beat()
        except Exception:
            log.exception("the keeper's sign of life could not be read")
        await asyncio.sleep(EVERY_S)
