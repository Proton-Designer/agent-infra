"""aiosqlite connection: WAL, foreign keys, busy timeout, single-writer lock.

One connection is shared, and SQLite shows a connection its own uncommitted rows. So a read made while ANOTHER task's write
transaction was open saw half of it (a quota release notice without the message it releases; a message before its hold was
stored). `fetchall` / `fetchone` therefore wait for the writer, except inside that writer's own transaction. A read that waits
longer than READ_WAIT_S is a bug (a write block that waits for somebody who is reading): it logs the write's call site and raises."""

from __future__ import annotations

import asyncio
import logging
import sys
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

import aiosqlite

log = logging.getLogger("hub.db")
READ_WAIT_S = 5.0
# which write transaction the running code is part of (tasks started inside it inherit this; it means nothing once it ended)
_TXN: ContextVar[object | None] = ContextVar("db_txn", default=None)


class ReadStalled(RuntimeError):
    """A read gave up waiting for a write transaction (never a normal condition: no write takes seconds)."""


def _call_site() -> str:
    """file:line (function) of the code that opened the write, past this module and contextlib."""
    frame = sys._getframe(1)  # noqa: SLF001
    while frame and frame.f_code.co_filename.endswith(("db/conn.py", "contextlib.py")):
        frame = frame.f_back
    if frame is None:
        return "unknown"
    return f"{frame.f_code.co_filename}:{frame.f_lineno} ({frame.f_code.co_name})"


class Database:
    """One shared connection; all writes serialized through `write()`."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn
        self._write_lock = asyncio.Lock()
        self._txn: object | None = None  # the open write transaction, if any
        self._writer = ""  # where the open write was started, for the log
        self.read_wait_s = READ_WAIT_S

    @classmethod
    async def open(cls, path: str, busy_timeout_ms: int = 5000) -> Database:
        conn = await aiosqlite.connect(path)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        await conn.execute("PRAGMA synchronous=NORMAL")
        await conn.commit()
        return cls(conn)

    @staticmethod
    async def _shielded(coro: Awaitable[Any]) -> None:
        """Run `coro` to completion even if the caller is cancelled (client disconnect). Without
        this a cancellation landing inside BEGIN/COMMIT/ROLLBACK can leave the shared connection
        mid-transaction and wedge every later writer."""
        task = asyncio.ensure_future(coro)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.wait({task})
            raise

    @asynccontextmanager
    async def write(self) -> AsyncIterator[aiosqlite.Connection]:
        """Exclusive write transaction: commits on success, rolls back on error or cancellation."""
        site = _call_site()
        async with self._write_lock:
            self._writer = site
            try:
                await self._shielded(self.conn.execute("BEGIN IMMEDIATE"))
            except BaseException:
                await self._shielded(self.conn.rollback())
                raise
            self._txn = object()
            mine = _TXN.set(self._txn)
            try:
                try:
                    yield self.conn
                except BaseException:
                    await self._shielded(self.conn.rollback())
                    raise
                else:
                    try:
                        await self._shielded(self.conn.commit())
                    except BaseException:
                        await self._shielded(self.conn.rollback())
                        raise
            finally:
                self._txn = None
                _TXN.reset(mine)

    @asynccontextmanager
    async def _reading(self) -> AsyncIterator[None]:
        """Committed rows only, unless the caller is the open transaction (it sees its own)."""
        if self._txn is not None and _TXN.get() is self._txn:
            yield
            return
        if not self._write_lock.locked():
            await self._write_lock.acquire()  # free: no wait, no timer
        else:
            try:
                await asyncio.wait_for(self._write_lock.acquire(), self.read_wait_s)
            except TimeoutError:
                message = (
                    f"a read waited {self.read_wait_s:g} s for the write opened at {self._writer}"
                )
                log.error(message)
                raise ReadStalled(message) from None
        try:
            yield
        finally:
            self._write_lock.release()

    async def fetchall(self, sql: str, params: tuple | dict = ()) -> list[aiosqlite.Row]:
        async with self._reading(), self.conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def fetchone(self, sql: str, params: tuple | dict = ()) -> aiosqlite.Row | None:
        async with self._reading(), self.conn.execute(sql, params) as cur:
            return await cur.fetchone()

    async def close(self) -> None:
        await self.conn.close()
