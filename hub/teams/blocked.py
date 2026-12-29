"""A member inside one long foreground command while messages arrive for it (TASK-214): count what waits, say it once per episode in the
team room. Ids and numbers only."""

from __future__ import annotations

from typing import Any

from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.delivery import addressed, received


async def waiting_since(db: Database, agent_id: str, since: str) -> int:
    """Unread DMs, mentions and team-room messages that arrived for the agent after `since`."""
    r = await db.fetchone(
        "SELECT COUNT(*) AS n FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:me"
        " JOIN rooms r ON r.id=m.room_id WHERE m.created_at>:since AND m.seq>mem.last_read_seq AND m.sender_id NOT IN (:me, 'system')"
        f" AND (mem.notify='all' OR {addressed.addressed_sql(':me')}) AND NOT {received.read_sql()}",
        {"me": agent_id, "since": since},
    )
    return int(r["n"]) if r else 0


async def judge(db: Database, agent_id: str, blocked_s: int) -> tuple[str, int] | None:
    """(since, waiting) when the agent counts as blocked: in a long command AND something is waiting for it."""
    if not blocked_s:
        return None
    since = in_seconds(-blocked_s)
    n = await waiting_since(db, agent_id, since)
    return (since, n) if n else None


async def announce(db: Database, state: Any, team: Any, agent_id: str, waiting: int) -> None:
    from hub.teams.pipeline import _room_system

    if team["room_id"]:
        text = f"{agent_id} is blocked in a long command; {waiting} message{'s' if waiting != 1 else ''} waiting."
        await _room_system(db, state, team["room_id"], text, team["lead_agent_id"])
