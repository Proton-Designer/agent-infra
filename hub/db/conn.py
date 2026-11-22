"""aiosqlite connection: WAL, foreign keys, busy timeout, single-writer lock."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from typing import Any

import aiosqlite


class Database:
    """One shared connection; all writes serialized through `write()`."""

    def __init__(self, conn: aiosqlite.Connection) -> None:
        self.conn = conn
        self._write_lock = asyncio.Lock()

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
        async with self._write_lock:
            try:
                await self._shielded(self.conn.execute("BEGIN IMMEDIATE"))
            except BaseException:
                await self._shielded(self.conn.rollback())
                raise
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

    async def fetchall(self, sql: str, params: tuple | dict = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def fetchone(self, sql: str, params: tuple | dict = ()) -> aiosqlite.Row | None:
        async with self.conn.execute(sql, params) as cur:
            return await cur.fetchone()

    async def close(self) -> None:
        await self.conn.close()
