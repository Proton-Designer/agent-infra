"""CHAT-NAMES field notes (roadmap 32, design 32 "without passing a name on each call"): does an app say which chat is calling?

For 7 days from the first call, count per connector kind which `_meta` keys and which header NAMES arrive. Never a value.
Kept in hub_state under `chat_fields`; after the 7 days nothing more is written, and the record stays to be read."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import now

KEY = "chat_fields"
FOR_S = 7 * 86400
MOST = 60  # names kept per kind and list: a caller chooses them, so they cannot grow the row without end
LONG = 80


def _count(into: dict[str, int], seen: Iterable[str]) -> None:
    for name in {str(s)[:LONG] for s in seen}:
        if name in into or len(into) < MOST:
            into[name] = into.get(name, 0) + 1


def _over(record: dict[str, Any]) -> bool:
    return record["since"] < in_seconds(-FOR_S)


async def note(db: Database, kind: str, meta: Iterable[str], headers: Iterable[str]) -> None:
    got = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY,))
    if got and _over(json.loads(got["value"])):
        return
    async with db.write() as c:
        cur = await c.execute("SELECT value FROM hub_state WHERE key=?", (KEY,))
        got = await cur.fetchone()
        record = json.loads(got["value"]) if got else {"since": now(), "kinds": {}}
        mine = record["kinds"].setdefault(kind, {"calls": 0, "meta": {}, "headers": {}})
        mine["calls"] += 1
        _count(mine["meta"], meta)
        _count(mine["headers"], (h.lower() for h in headers))
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'chat-names') "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (KEY, json.dumps(record, sort_keys=True), now()),
        )
