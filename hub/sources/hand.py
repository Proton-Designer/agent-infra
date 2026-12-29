"""How a collector's pass hands what is new to the sort queue, and learns that it has to stop.

A pass takes a `Hand` when it starts and asks `stopped` inside every write: after Disconnect nothing of that source is
written any more, also by a pass that was under way. `put` queues only while sorting is on, and only what came since the
source began to be read for sorting (`options.since`, kept by hub/collectors/loop.py): old mail, events and files stay
unread."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from hub.collectors import config
from hub.collectors.config import Config
from hub.db.conn import Database
from hub.items.store import iso
from hub.sources import queue
from hub.sources.base import Pointer


@dataclass(frozen=True)
class Hand:
    name: str  # the collector
    source_id: str = ""  # "" = nothing of this pass is queued
    mark: str | None = None  # `connected_at` when it began; None = he never connected this one
    since: str = ""


async def row_of(db: Database, collector: str) -> aiosqlite.Row | None:
    return await db.fetchone("SELECT * FROM sources WHERE collector=?", (collector,))


def options(row: Any) -> dict[str, Any]:
    try:
        got = json.loads(row["options"])
    except ValueError:
        return {}
    return got if isinstance(got, dict) else {}


async def begin(db: Database, name: str, cfg: Config) -> Hand | None:
    """None: he disconnected it, so it is not read."""
    row = await row_of(db, name)
    if row is None:
        return Hand(name)
    if row["state"] != "on":
        return None
    since = str(options(row).get("since") or "")
    queued = since and await config.sorter_mode(db, cfg) != "off"
    return Hand(name, row["id"] if queued else "", row["connected_at"] or "", since)


async def stopped(db: Database, hand: Hand) -> bool:
    """Disconnected, or connected anew, since the pass began."""
    row = await row_of(db, hand.name)
    if row is None:
        return hand.mark is not None
    return row["state"] != "on" or (
        hand.mark is not None and (row["connected_at"] or "") != hand.mark
    )


async def put(
    db: Database,
    c: aiosqlite.Connection,
    hand: Hand,
    cfg: Config,
    outside_id: str,
    thread_id: str,
    at: datetime,
    now: datetime,
) -> bool:
    """Inside the pass's write transaction."""
    if not hand.source_id or iso(at) < hand.since:
        return False
    if await config.sorter_mode(db, cfg) == "off":
        return False
    return await queue.put(c, Pointer(hand.source_id, outside_id, thread_id, at), now)


async def count_private(
    db: Database, c: aiosqlite.Connection, hand: Hand, cfg: Config, at: datetime
) -> None:
    """A mail nobody hands to the sorter: one more on that day, so that it does not vanish without a word."""
    if not hand.source_id or iso(at) < hand.since:
        return
    if await config.sorter_mode(db, cfg) == "off":
        return
    await c.execute(
        "INSERT INTO source_private(source_id, day, n) VALUES (?,?,1)"
        " ON CONFLICT(source_id, day) DO UPDATE SET n=n+1",
        (hand.source_id, day_of(at, cfg.tz)),
    )


def day_of(at: datetime, tz: str) -> str:
    return f"{at.astimezone(ZoneInfo(tz)):%Y-%m-%d}"


async def private_on(db: Database, now: datetime, tz: str) -> int:
    """How many of today's mails were left unread as private: a number for the Skipped list."""
    row = await db.fetchone(
        "SELECT COALESCE(SUM(n), 0) AS n FROM source_private WHERE day=?", (day_of(now, tz),)
    )
    assert row is not None  # an aggregate
    return row["n"]
