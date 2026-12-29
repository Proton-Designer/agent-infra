"""A read made while another task's write transaction is open must not see its rows, and (DB-READ-CONN) must not wait for
it either: a database file has read-only connections beside the one writer; `:memory:` still waits."""

from __future__ import annotations

import asyncio
import logging
import sqlite3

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
    assert (
        await asyncio.wait_for(one, 2) == 0 and await asyncio.wait_for(both, 2) == []
    )  # no waiting, no half
    go.set()
    await job
    assert await count(db) == 2  # committed: seen at once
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


async def test_a_task_that_outlives_its_transaction_reads_like_anyone_else(tmp_path):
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
        await asyncio.wait_for(
            child, 2
        )  # an old transaction's task gets no view into this one, and does not wait
    assert seen == [1]
    await db.close()


async def slow_read(db: Database, entered: asyncio.Event, go: asyncio.Event) -> None:
    """A read that keeps its connection until `go`."""
    async with db._reading():
        entered.set()
        await go.wait()


async def test_a_slow_read_delays_neither_another_read_nor_a_write(tmp_path):
    db = await make(tmp_path)
    entered, go = asyncio.Event(), asyncio.Event()
    slow = asyncio.create_task(slow_read(db, entered, go))
    await entered.wait()
    assert await asyncio.wait_for(count(db), 1) == 0
    async with asyncio.timeout(1), db.write() as c:
        await c.execute("INSERT INTO t VALUES (1)")
    assert await asyncio.wait_for(count(db), 1) == 1 and not slow.done()
    go.set()
    await slow
    await db.close()


async def test_a_write_block_may_wait_for_an_outsiders_read(tmp_path):
    """This was a deadlock that ended in ReadStalled while every read took the writer's lock."""
    db = await make(tmp_path)
    start = asyncio.Event()

    async def outsider() -> int:  # created before the write: not part of its transaction
        await start.wait()
        return await count(db)

    reader = asyncio.create_task(outsider())
    async with db.write() as c:
        await c.execute("INSERT INTO t VALUES (1)")
        start.set()
        assert await asyncio.wait_for(reader, 2) == 0
    await db.close()


async def test_a_stalled_read_names_the_reads_that_hold_the_connections_not_an_old_write(
    tmp_path, caplog
):
    db = await make(tmp_path)  # its CREATE TABLE is a finished write: it must not be blamed
    db.read_wait_s = 0.2
    go = asyncio.Event()
    entered = [asyncio.Event() for _ in range(4)]
    slow = [asyncio.create_task(slow_read(db, e, go)) for e in entered]
    await asyncio.gather(*(e.wait() for e in entered))
    with caplog.at_level(logging.ERROR, logger="hub.db"), pytest.raises(ReadStalled) as stalled:
        await count(db)
    said = str(stalled.value)
    assert "(count)" in said and said.count("the read at ") == 4 and "(slow_read), held " in said
    assert "make" not in said and "write" not in said
    go.set()
    await asyncio.gather(*slow)
    assert await count(db) == 0  # the pool is whole again
    await db.close()


async def test_in_memory_a_stalled_read_names_the_open_write(caplog):
    db = await Database.open(":memory:")
    async with db.write() as c:
        await c.execute("CREATE TABLE t (n INTEGER)")
    db.read_wait_s = 0.2
    start = asyncio.Event()

    async def outsider() -> int:
        await start.wait()
        return await count(db)

    reader = asyncio.create_task(outsider())

    async def the_stuck_write() -> None:
        async with db.write() as c:
            await c.execute("INSERT INTO t VALUES (1)")
            start.set()
            await reader

    with caplog.at_level(logging.ERROR, logger="hub.db"), pytest.raises(ReadStalled) as stalled:
        await asyncio.wait_for(the_stuck_write(), 5)
    assert "the write at " in str(stalled.value) and "(the_stuck_write), held " in str(
        stalled.value
    )
    assert any("the_stuck_write" in r.getMessage() for r in caplog.records)
    assert await count(db) == 0  # rolled back, and the database is usable again
    async with db.write() as c:
        await c.execute("INSERT INTO t VALUES (2)")
    assert await count(db) == 1
    await db.close()


async def test_a_write_that_waits_long_says_for_whom_and_still_runs(tmp_path, caplog):
    db = await make(tmp_path)
    db.read_wait_s = 0.1
    inside, go = asyncio.Event(), asyncio.Event()

    async def the_long_write() -> None:
        async with db.write():
            inside.set()
            await go.wait()

    async def the_patient_write() -> None:
        async with db.write() as c:
            await c.execute("INSERT INTO t VALUES (1)")

    first = asyncio.create_task(the_long_write())
    await inside.wait()
    with caplog.at_level(logging.ERROR, logger="hub.db"):
        second = asyncio.create_task(the_patient_write())
        await asyncio.sleep(0.3)
        assert not second.done()
        go.set()
        await asyncio.gather(first, second)
    said = [r.getMessage() for r in caplog.records]
    assert len(said) == 1 and "(the_patient_write) has waited" in said[0]
    assert "(the_long_write), held " in said[0]
    assert await count(db) == 1
    await db.close()


async def test_a_reader_cannot_write_and_a_commit_is_seen_by_every_reader(tmp_path):
    db = await make(tmp_path)
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        await db.fetchall("INSERT INTO t VALUES (9)")
    for n in range(1, 9):  # more reads than readers: none is left on an old snapshot
        async with db.write() as c:
            await c.execute("INSERT INTO t VALUES (?)", (n,))
        assert await count(db) == n
    await db.close()


async def test_a_cancelled_read_gives_its_connection_back(tmp_path):
    db = await make(tmp_path)
    go = asyncio.Event()
    for _ in range(8):
        entered = asyncio.Event()
        job = asyncio.create_task(slow_read(db, entered, go))
        await entered.wait()
        job.cancel()
        await asyncio.gather(job, return_exceptions=True)
    assert await asyncio.wait_for(count(db), 1) == 0
    assert db._idle.qsize() == 4 and not db._holds
    await db.close()
