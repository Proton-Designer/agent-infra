"""What waits to be sorted (table `sort_queue`): pointers only. Every function is plain SQL inside the CALLER's write
transaction, so that a source can store its pointers and its cursor together and the sorter its batch and its results.

A pointer is known by (source, outside id) and is queued once, also after it is done. Only sources that are `on` are taken
from: after Disconnect nothing of that source is read again."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

import aiosqlite

from hub.items.store import iso, when
from hub.sources.base import Pointer

ON = "source_id IN (SELECT id FROM sources WHERE state='on')"


async def put(c: aiosqlite.Connection, p: Pointer, now: datetime) -> bool:
    """False: known already."""
    cur = await c.execute(
        "INSERT INTO sort_queue(source_id, outside_id, thread_id, arrived_at, queued_at) VALUES (?,?,?,?,?)"
        " ON CONFLICT(source_id, outside_id) DO NOTHING",
        (p.source_id, p.outside_id, p.thread_id, iso(p.arrived_at), iso(now)),
    )
    return cur.rowcount == 1


async def take(
    c: aiosqlite.Connection,
    now: datetime,
    quiet: timedelta,
    longest: timedelta,
    limit: int,
    batch_id: str,
) -> list[Pointer]:
    """Whole conversations, the longest waiting first, up to `limit` pointers. A conversation is ready when nothing new came
    for `quiet`, or when its oldest waits `longest`. It is left alone while one of its pointers is held back (give_back) or
    is in another batch. The first one is taken whole even when it alone is longer than `limit`."""
    async with c.execute(
        "SELECT source_id, thread_id, COUNT(*) AS n FROM sort_queue"  # noqa: S608  a constant of this module
        f" WHERE state IN ('waiting','taken') AND {ON} GROUP BY source_id, thread_id"
        " HAVING SUM(state='taken')=0 AND SUM(COALESCE(not_before, '') > ?)=0"
        " AND (MAX(arrived_at) <= ? OR MIN(queued_at) <= ?)"
        " ORDER BY MIN(queued_at), MIN(arrived_at), source_id, thread_id",
        (iso(now), iso(now - quiet), iso(now - longest)),
    ) as cur:
        ready = list(await cur.fetchall())
    out: list[Pointer] = []
    for r in ready:
        if out and len(out) + r["n"] > limit:
            break
        async with c.execute(
            "SELECT * FROM sort_queue WHERE source_id=? AND thread_id=? AND state='waiting'"
            " ORDER BY arrived_at, outside_id",
            (r["source_id"], r["thread_id"]),
        ) as cur:
            rows = list(await cur.fetchall())
        await c.execute(
            "UPDATE sort_queue SET state='taken', batch_id=?, not_before=NULL WHERE source_id=? AND thread_id=?"
            " AND state='waiting'",
            (batch_id, r["source_id"], r["thread_id"]),
        )
        out += [_pointer(x) for x in rows]
        if len(out) >= limit:
            break
    return out


def _pointer(r: aiosqlite.Row) -> Pointer:
    at = when(r["arrived_at"])
    assert at is not None  # NOT NULL
    return Pointer(r["source_id"], r["outside_id"], r["thread_id"], at)


async def done(c: aiosqlite.Connection, batch_id: str) -> int:
    """The batch is sorted. What `drop` took out of it stays dropped."""
    cur = await c.execute(
        "UPDATE sort_queue SET state='done', last_error=NULL WHERE batch_id=? AND state='taken'",
        (batch_id,),
    )
    return cur.rowcount


async def give_back(c: aiosqlite.Connection, batch_id: str, not_before: datetime, code: str) -> int:
    """It could not be sorted: it waits again, not before `not_before`. `code` is our own short word."""
    cur = await c.execute(
        "UPDATE sort_queue SET state='waiting', batch_id=NULL, attempts=attempts+1, not_before=?, last_error=?"
        " WHERE batch_id=? AND state='taken'",
        (iso(not_before), code[:40], batch_id),
    )
    return cur.rowcount


async def drop(c: aiosqlite.Connection, pointers: Sequence[Pointer], code: str) -> int:
    """These are never sorted: deleted at the source, or given up. They stay known."""
    n = 0
    for p in pointers:
        cur = await c.execute(
            "UPDATE sort_queue SET state='dropped', last_error=? WHERE source_id=? AND outside_id=?"
            " AND state IN ('waiting','taken')",
            (code[:40], p.source_id, p.outside_id),
        )
        n += cur.rowcount
    return n


async def oldest_waiting(c: aiosqlite.Connection) -> datetime | None:
    """Since when something has waited to be sorted."""
    async with c.execute(
        f"SELECT MIN(queued_at) AS at FROM sort_queue WHERE state IN ('waiting','taken') AND {ON}"  # noqa: S608
    ) as cur:
        row = await cur.fetchone()
    return when(row["at"]) if row else None


async def purge(
    c: aiosqlite.Connection, before: datetime, calendar_before: datetime | None = None
) -> int:
    """Finished pointers queued before `before`; those of a calendar before `calendar_before`, if that is earlier: it is listed
    anew every minute, so an id forgotten while its event is still ahead would be sorted again."""
    await c.execute("DELETE FROM source_private WHERE day < ?", (iso(before)[:10],))
    cur = await c.execute(
        "DELETE FROM sort_queue WHERE state IN ('done','dropped') AND queued_at < CASE WHEN source_id IN"
        " (SELECT id FROM sources WHERE kind='calendar') THEN ? ELSE ? END",
        (iso(min(before, calendar_before or before)), iso(before)),
    )
    return cur.rowcount


async def burst(c: aiosqlite.Connection, p: Pointer, now: datetime, quiet: timedelta) -> bool:
    """`put` for a thing that changes many times in a row (a file): a change within `quiet` of the last one is part of it.
    True: a new entry."""
    async with c.execute(
        "SELECT outside_id, arrived_at, state FROM sort_queue WHERE source_id=? AND thread_id=?"
        " ORDER BY arrived_at DESC LIMIT 1",
        (p.source_id, p.thread_id),
    ) as cur:
        last = await cur.fetchone()
    if last is None:
        return await put(c, p, now)
    at = when(last["arrived_at"])
    assert at is not None  # NOT NULL
    if p.arrived_at <= at:  # seen already
        return False
    # the entry before is being sorted, or was: what came after it is news of its own
    if p.arrived_at - at >= quiet or last["state"] != "waiting":
        return await put(c, p, now)
    await c.execute(
        "UPDATE sort_queue SET arrived_at=? WHERE source_id=? AND outside_id=?",
        (iso(p.arrived_at), p.source_id, last["outside_id"]),
    )
    return False
