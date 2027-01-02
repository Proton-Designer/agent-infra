"""aiosqlite connections: WAL, foreign keys, busy timeout, one writer plus a small pool of read-only readers.

All writes go through `write()` on the one writer connection, serialised by a lock. SQLite shows a connection its own
uncommitted rows, so `fetchall` / `fetchone` use a READER connection (committed rows only: WAL lets it read beside the writer
and beside other readers, nobody waits), except inside the running code's own write transaction, which reads on the writer and
sees its own rows. A read made while another task's write is open therefore returns the state BEFORE that write: code that
must decide on the latest rows reads inside `write()`. `:memory:` has no second connection to the same data, so there a read
takes the writer's lock. A read that waits longer than READ_WAIT_S for a connection is a bug: it logs who holds it and raises."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import sys
from collections import Counter
from collections.abc import AsyncIterator, Awaitable
from contextlib import asynccontextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Any

import aiosqlite

log = logging.getLogger("hub.db")
READ_WAIT_S = 5.0
READERS = 4
# which write transaction the running code is part of (tasks started inside it inherit this; it means nothing once it ended)
_TXN: ContextVar[object | None] = ContextVar("db_txn", default=None)


class ReadStalled(RuntimeError):
    """A read gave up waiting for a connection (never a normal condition: no statement takes seconds)."""


def _call_site() -> str:
    """file:line (function) of the code that asked for the connection, past this module and contextlib."""
    frame = sys._getframe(1)  # noqa: SLF001
    while frame and frame.f_code.co_filename.endswith(("db/conn.py", "contextlib.py")):
        frame = frame.f_back
    if frame is None:
        return "unknown"
    return f"{frame.f_code.co_filename}:{frame.f_lineno} ({frame.f_code.co_name})"


SLOW_S = 1.0  # database work longer than this is counted for the daily numbers
SITES = 5


class SlowWork:
    """How often somebody waited for the database, or a write held it, for over SLOW_S, and where in the code. Code places only,
    never a statement or a value."""

    def __init__(self) -> None:
        self.n, self.longest, self.sites = 0, 0.0, Counter()

    def add(self, what: str, site: str, seconds: float) -> None:
        if seconds < SLOW_S:
            return
        self.n += 1
        self.longest = max(self.longest, seconds)
        self.sites[f"{what} {site.rsplit('/agent-infra/', 1)[-1]}"[:120]] += 1

    def taken(self, before: str | None, day: str) -> str:
        """What to store: the day's figures so far, with these added. Starts at nothing again."""
        days: dict[str, Any] = {}
        with contextlib.suppress(ValueError, TypeError):
            days = dict(json.loads(before or "{}"))
        old = days.get(day)
        had: dict[str, Any] = old if isinstance(old, dict) else {}
        sites = Counter(had.get("sites") or {}) + self.sites
        days[day] = {
            "n": had.get("n", 0) + self.n,
            "longest_ms": max(had.get("longest_ms", 0), round(self.longest * 1000)),
            "sites": dict(sites.most_common(SITES)),
        }
        self.n, self.longest, self.sites = 0, 0.0, Counter()
        return json.dumps({d: days[d] for d in sorted(days)[-3:]})


class Database:
    """One writer connection (all writes through `write()`) and, for a database file, `readers` read-only ones."""

    def __init__(
        self, conn: aiosqlite.Connection, readers: tuple[aiosqlite.Connection, ...] = ()
    ) -> None:
        self.conn = conn
        self._write_lock = asyncio.Lock()
        self._txn: object | None = None  # the open write transaction, if any
        self._readers = readers
        self._idle: asyncio.Queue[aiosqlite.Connection] = asyncio.Queue()
        for r in readers:
            self._idle.put_nowait(r)
        # who has a connection right now, for the stall log: token -> (read|write, call site, since)
        self._holds: dict[object, tuple[str, str, float]] = {}
        self.slow = SlowWork()
        self.read_wait_s = READ_WAIT_S

    @classmethod
    async def open(cls, path: str, busy_timeout_ms: int = 5000, readers: int = READERS) -> Database:
        conn = await cls._connect(path, busy_timeout_ms)
        await conn.execute("PRAGMA journal_mode=WAL")
        await conn.commit()
        pool: list[aiosqlite.Connection] = []
        if path and ":memory:" not in path:
            for _ in range(readers):
                # autocommit: Python's implicit BEGIN before a (refused) write would otherwise stay open and leave this
                # reader on one old snapshot for good
                r = await cls._connect(path, busy_timeout_ms, isolation_level=None)
                await r.execute("PRAGMA query_only=ON")  # a write through fetch* fails loudly
                pool.append(r)
        return cls(conn, tuple(pool))

    @staticmethod
    async def _connect(path: str, busy_timeout_ms: int, **kw: Any) -> aiosqlite.Connection:
        conn = await aiosqlite.connect(path, **kw)
        conn.row_factory = aiosqlite.Row
        await conn.execute("PRAGMA foreign_keys=ON")
        await conn.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        await conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _holders(self, kind: str | None = None) -> str:
        now = monotonic()
        held = [
            f"the {k} at {site}, held {now - since:.1f} s"
            for k, site, since in self._holds.values()
            if kind in (None, k)
        ]
        return "; ".join(held) or "nobody (the event loop itself was stalled)"

    @asynccontextmanager
    async def _holding(self, kind: str, site: str) -> AsyncIterator[None]:
        token = object()
        self._holds[token] = (kind, site, monotonic())
        try:
            yield
        finally:
            since = self._holds.pop(token)[2]
            if kind == "write":
                self.slow.add("write held", site, monotonic() - since)

    def _log_slow_write(self, site: str) -> None:
        log.error(f"a write at {site} has waited {self.read_wait_s:g} s for {self._holders()}")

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
        warn = None
        if self._write_lock.locked():  # a write waits as long as it must, but says what for
            warn = asyncio.get_running_loop().call_later(
                self.read_wait_s, self._log_slow_write, site
            )
        asked = monotonic()
        try:
            await self._write_lock.acquire()
        finally:
            self.slow.add("write waited", site, monotonic() - asked)
            if warn is not None:
                warn.cancel()
        try:
            async with self._holding("write", site):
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
        finally:
            self._write_lock.release()

    async def _wait_for(self, what: Awaitable[Any], site: str) -> Any:
        asked = monotonic()
        try:
            got = await asyncio.wait_for(what, self.read_wait_s)
            self.slow.add("read waited", site, monotonic() - asked)
            return got
        except TimeoutError:
            self.slow.add("read waited", site, self.read_wait_s)
            message = f"a read at {site} waited {self.read_wait_s:g} s for {self._holders()}"
            log.error(message)
            raise ReadStalled(message) from None

    @asynccontextmanager
    async def _reading(self) -> AsyncIterator[aiosqlite.Connection]:
        """The connection to read on: the writer inside its own transaction (it sees its own rows), else one that shows
        committed rows only."""
        if self._txn is not None and _TXN.get() is self._txn:
            yield self.conn
            return
        site = _call_site()
        if not self._readers:  # :memory: has only the writer, so wait until no write is open
            if not self._write_lock.locked():
                await self._write_lock.acquire()  # free: no wait, no timer
            else:
                await self._wait_for(self._write_lock.acquire(), site)
            try:
                async with self._holding("read", site):
                    yield self.conn
            finally:
                self._write_lock.release()
            return
        if not self._idle.empty():
            reader = self._idle.get_nowait()
        else:
            reader = await self._wait_for(self._idle.get(), site)
        try:
            async with self._holding("read", site):
                yield reader
        finally:
            self._idle.put_nowait(reader)

    @asynccontextmanager
    async def read(self) -> AsyncIterator[aiosqlite.Connection]:
        """For several reads by functions that take a connection: committed rows only, and nobody who writes waits for it. Not
        one snapshot: each statement sees what is committed when it runs. No other read of this Database inside it."""
        async with self._reading() as conn:
            yield conn

    async def fetchall(self, sql: str, params: tuple | dict = ()) -> list[aiosqlite.Row]:
        async with self._reading() as conn, conn.execute(sql, params) as cur:
            return list(await cur.fetchall())

    async def fetchone(self, sql: str, params: tuple | dict = ()) -> aiosqlite.Row | None:
        async with self._reading() as conn, conn.execute(sql, params) as cur:
            return await cur.fetchone()

    async def close(self) -> None:
        for r in self._readers:
            await r.close()
        await self.conn.close()
