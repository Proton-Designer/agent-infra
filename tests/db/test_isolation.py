"""The hub has one connection: a read made while another task's write transaction is open must not see its rows."""

from __future__ import annotations

import asyncio
import logging

import pytest

from hub.db.conn import Database, ReadStalled


async def make(tmp_path) -> Database:
    db = await Database.open(str(tmp_path / "x.db"))
    async with db.write() as c:
        await c.execute("CREATE TABLE t (n INTEGER)")
    return db


async def count(db: Database) -> int:
    row = await db.fetchone("SELECT COUNT(*) AS n FROM t")
    assert row is not None
    return row["n"]


async def test_another_task_sees_a_transaction_whole_or_not_at_all(tmp_path):
    db = await make(tmp_path)
    half, go = asyncio.Event(), asyncio.Event()

    async def writer() -> None:
        async with db.write() as c:
            await c.execute("INSERT INTO t VALUES (1)")
            half.set()
            await go.wait()
            await c.execute("INSERT INTO t VALUES (2)")

    job = asyncio.create_task(writer())
    await half.wait()
    one = asyncio.create_task(count(db))
    both = asyncio.create_task(db.fetchall("SELECT n FROM t"))
    await asyncio.sleep(0.05)
    assert not one.done() and not both.done()  # waiting for the writer
    go.set()
    assert await one == 2 and len(await both) == 2
    await job
    await db.close()


async def test_a_rolled_back_row_is_never_seen(tmp_path):
    db = await make(tmp_path)
    half = asyncio.Event()

    async def writer() -> None:
        async with db.write() as c:
            await c.execute("INSERT INTO t VALUES (1)")
            half.set()
            await asyncio.sleep(0.05)
            raise ValueError("nothing happened")

    job = asyncio.create_task(writer())
    await half.wait()
    assert await count(db) == 0
    assert isinstance((await asyncio.gather(job, return_exceptions=True))[0], ValueError)
    await db.close()


async def test_the_writer_reads_its_own_rows_also_from_tasks_it_starts(tmp_path):
    db = await make(tmp_path)
    async with db.write() as c:
        await c.execute("INSERT INTO t VALUES (1)")
        assert await asyncio.wait_for(count(db), 2) == 1
        assert await asyncio.wait_for(asyncio.gather(count(db), count(db)), 2) == [
            1,
            1,
        ]  # no deadlock
    assert await count(db) == 1
    await db.close()


async def test_a_task_that_outlives_its_transaction_waits_like_anyone_else(tmp_path):
    db = await make(tmp_path)
    start, seen = asyncio.Event(), []

    async def late() -> None:
        await start.wait()
        seen.append(await count(db))

    async with db.write() as c:
        await c.execute("INSERT INTO t VALUES (1)")
        child = asyncio.create_task(late())
    async with db.write() as c:
        await c.execute("INSERT INTO t VALUES (2)")
        start.set()
        await asyncio.sleep(0.05)
        assert not child.done()  # an old transaction's task gets no view into this one
    await child
    assert seen == [2]
    await db.close()


async def test_a_write_that_waits_for_another_tasks_read_fails_fast_and_says_where(
    tmp_path, caplog
):
    db = await make(tmp_path)
    db.read_wait_s = 0.2
    start = asyncio.Event()

    async def outsider() -> int:  # created before the write: not part of its transaction
        await start.wait()
        return await count(db)

    reader = asyncio.create_task(outsider())

    async def the_stuck_write() -> None:
        async with db.write() as c:
            await c.execute("INSERT INTO t VALUES (1)")
            start.set()
            await reader  # a deadlock: it waits for a read that waits for this write

    with caplog.at_level(logging.ERROR, logger="hub.db"), pytest.raises(ReadStalled) as stalled:
        await asyncio.wait_for(the_stuck_write(), 5)
    assert "test_isolation.py" in str(stalled.value) and "the_stuck_write" in str(stalled.value)
    assert any("the_stuck_write" in r.getMessage() for r in caplog.records)
    assert await count(db) == 0  # rolled back, and the database is usable again
    async with db.write() as c:
        await c.execute("INSERT INTO t VALUES (2)")
    assert await count(db) == 1
    await db.close()
