"""The Now card with an agent's first reply. The MCP layer calls this once per answer; nothing here knows about MCP or HTTP."""

from __future__ import annotations

from datetime import datetime

from hub.db.conn import Database
from hub.facts import card, service


async def for_session(
    db: Database, session_key: str | None, mode: str, now: datetime, tz: str = "UTC"
) -> str | None:
    """The card, once per session and again when it changed. In shadow nothing is sent and nothing is noted, or a session that
    is open when facts are switched on would never get it. No key: a session starts, it always gets the card."""
    if mode != "on":
        return None
    await service.settle(db, now, tz)  # a trip that ended since the card was built is not on it
    if session_key is None:
        row = await db.fetchone("SELECT text FROM fact_cards")
        return row["text"] if row else None
    return await card.serve(db, session_key, now)
