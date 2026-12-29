"""Two callers at the same moment, every time and not only when the machine is busy.

A read outside `write()` shows the state before a write that is still open (hub/db/conn.py). So the race is: both read, then both
write. `at_once` makes exactly that happen: it holds the writer while every caller goes as far as it gets without it, then lets them
go on, one write after the other."""

from __future__ import annotations

import asyncio
import contextvars
import time
from collections.abc import Awaitable
from typing import Any

from hub.db.conn import Database


async def at_once(db: Database, *calls: Awaitable[Any], patience_s: float = 3.0) -> list[Any]:
    """The result (or the exception) of each call, in the order given. Which of them is first in line for the writer is NOT given
    unless one of them only writes: a test must hold either way. `patience_s`: how long to wait for one that has not come to the
    writer yet (it asks git, or waits for the other's own lock)."""

    async def run(call: Awaitable[Any]) -> Any:
        return await call

    def there() -> int:
        return sum(t.done() for t in tasks) + len(db._write_lock._waiters or ())  # noqa: SLF001

    # taken here: a task made inside the write would count as part of it
    outside = contextvars.copy_context()
    async with db.write():
        tasks = [asyncio.create_task(run(call), context=outside.copy()) for call in calls]
        until = time.monotonic() + patience_s
        while there() < len(tasks) and time.monotonic() < until:  # noqa: ASYNC110  (nothing tells who waits)
            await asyncio.sleep(0.01)
    return await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 60)
