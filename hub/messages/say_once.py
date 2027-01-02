"""SAY-ONCE on the hub: the records of hub_teams/say_once.py (the rule is there), one row of hub_state per alarm and subject.

`bad` and `good` read and write in the CALLER'S transaction, the one that also puts the message before the owner: two at the same
moment tell once, and one that fails leaves no mark. Times, levels and counts only, never a text."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.console import timefmt
from hub.db.util import now as utc_now
from hub_teams import say_once as rule
from hub_teams.say_once import Said

KEY = "told:"
KEEP_DAYS = 30


async def _load(c: Any, key: str) -> Any:
    async with c.execute("SELECT value FROM hub_state WHERE key=?", (key,)) as cur:
        return _read(await cur.fetchone())


def _read(row: Any) -> Any:
    try:
        return json.loads(row[0]) if row else {}
    except ValueError:
        return {}


async def _keep(c: Any, key: str, had: Any, said: Said) -> Said:
    if said.record and said.record != had:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'say_once')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(said.record), utc_now()),
        )
    return said


async def bad(
    c: Any,
    alarm: str,
    subject: str,
    at: datetime,
    *,
    level: int = 1,
    remind: float | None = None,
    event: bool = False,
) -> Said:
    key = f"{KEY}{alarm}:{subject}"
    had = await _load(c, key)
    said = rule.bad(had, at.timestamp(), level=level, remind=remind, event=event)
    if said.tell:
        old = (at - timedelta(days=KEEP_DAYS)).isoformat()
        await c.execute(
            "DELETE FROM hub_state WHERE substr(key,1,?)=? AND updated_at < ?", (len(KEY), KEY, old)
        )
    return await _keep(c, key, had, said)


async def good(c: Any, alarm: str, subject: str, at: datetime, *, clear: bool = True) -> Said:
    key = f"{KEY}{alarm}:{subject}"
    had = await _load(c, key)
    return await _keep(c, key, had, rule.good(had, at.timestamp(), clear=clear))


async def seed(c: Any, alarm: str, subject: str, at: datetime) -> None:
    """This alarm is on and was told at `at`, as its owner's own note says; kept only where there is no record. So it is not told
    again, and its all-clear still goes out."""
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'say_once') ON CONFLICT(key) DO NOTHING",
        (f"{KEY}{alarm}:{subject}", json.dumps(rule.told(at.timestamp())), utc_now()),
    )


async def shaky(c: Any, alarm: str, subject: str, at: datetime) -> None:
    key = f"{KEY}{alarm}:{subject}"
    had = await _load(c, key)
    await _keep(c, key, had, Said(False, rule.shaky(had, at.timestamp())))


async def waits(db: Any, alarm: str, subject: str, at: datetime) -> bool:
    """It happened again inside the 6 hours, was not told yet, and they are over: to ask often, without a write."""
    had = _read(
        await db.fetchone("SELECT value FROM hub_state WHERE key=?", (f"{KEY}{alarm}:{subject}",))
    )
    return isinstance(had, dict) and bool(had.get("n")) and rule.bad(had, at.timestamp()).tell


async def owed(db: Any, alarm: str) -> list[str]:
    """The subjects that were told and have had no all-clear yet."""
    prefix = f"{KEY}{alarm}:"
    rows = await db.fetchall(
        "SELECT key FROM hub_state WHERE substr(key,1,?)=? AND json_extract(value,'$.owed')=1 ORDER BY key",
        (len(prefix), prefix),
    )
    return [r["key"][len(prefix) :] for r in rows]


def often(said: Said) -> str:
    return rule.often(said, timefmt.w12(datetime.fromtimestamp(said.since, UTC)))


async def due(db: Any, alarm: str, subject: str, at: datetime, *, good: bool = False) -> bool:
    """Whether `bad` (or `good`) would speak now: for a line that names several subjects. The decision is the one in the write."""
    key = f"{KEY}{alarm}:{subject}"
    had = _read(await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,)))
    look = rule.good if good else rule.bad
    return look(had, at.timestamp()).tell
