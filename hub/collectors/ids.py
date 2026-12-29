"""The ids one call is known by, the same from an invitation mail and from the calendar."""

from __future__ import annotations

import re
from datetime import UTC, datetime

import aiosqlite

from hub.items.store import Alias, Item, ical_alias, iso

ONCE = datetime(1970, 1, 1, tzinfo=UTC)
_ROOM = re.compile(
    r"(?:meet\.google\.com/|\b)([a-z]{3}-[a-z]{4}-[a-z]{3})\b|\bzoom\.us/(?:j|my|w)/(\d{9,11})\b"
    r"|\b(?i:meeting id)\s*:?\s*(\d{3}[ -]?\d{3,4}[ -]?\d{3,4})\b"
)


def ical_aliases(uid: str, start: datetime, *, single: bool) -> list[Alias]:
    """A single event keeps one alias without its date: an invitation written before it was moved still finds it."""
    return [ical_alias(uid, start), *([ical_alias(uid, ONCE)] if single else [])]


def room_id(text: str) -> str | None:
    """The one meeting room in it. None: none, or two."""
    found = {
        re.sub(r"\D", "", m[2] or m[3]) if m[2] or m[3] else m[1] for m in _ROOM.finditer(text)
    }
    return found.pop() if len(found) == 1 else None


def meeting_alias(room: str, uid: str, start: datetime) -> Alias:
    """With the event it belongs to: every date of a series, and all calls in a personal room, share one room id, and an alias
    is one item's only."""
    return "meeting", f"{room}|{uid}|{iso(start)}"


async def on_calendar(c: aiosqlite.Connection, item_id: str) -> bool:
    async with c.execute(
        "SELECT 1 FROM item_aliases WHERE item_id=? AND source='calendar_event'", (item_id,)
    ) as cur:
        return await cur.fetchone() is not None


async def free_flight(c: aiosqlite.Connection, alias: Alias, origin: str = "") -> None:
    """His calendar, or a sender on one of his lists (`origin`), speaks of this flight. What a sender on none of them wrote of that
    number before (another time, that it is cancelled) stays an item of its own: it must not silence the reminders of this one."""
    item = await item_of(c, alias) if alias[0] == "flight" else None
    if (
        item
        and item.detail.get("origin", origin) != origin
        and not item.detail.get("vouched")
        and not await on_calendar(c, item.id)
    ):
        await c.execute("DELETE FROM item_aliases WHERE source=? AND outside_id=?", alias)


async def item_of(c: aiosqlite.Connection, alias: Alias) -> Item | None:
    async with c.execute(
        "SELECT i.* FROM item_aliases a JOIN items i ON i.id=a.item_id WHERE a.source=? AND a.outside_id=?",
        alias,
    ) as cur:
        row = await cur.fetchone()
    return Item.of(row) if row else None
