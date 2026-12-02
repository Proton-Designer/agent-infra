"""WAKE-GAP: agents nobody can wake. A live Claude Code agent (a team member, or a session seen in the last week) with no wake that
rings and nobody listening for it (no connection, doorbell or channel) reads its messages only at its next turn: for an idle
member that can be never. Said on the System panel and to the sender (hub.delivery.queue.not_wakeable); nothing is probed."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.db.conn import Database
from hub.delivery import queue

SEEN_S = 7 * 24 * 3600  # a non-member session counts while it was seen this recently


async def agents(db: Database) -> list[str]:
    """Ids of active Claude Code agents that cannot be woken, sorted."""
    now = datetime.now(UTC)
    rows = await db.fetchall(
        "SELECT a.id FROM agents a LEFT JOIN presence p ON p.agent_id=a.id WHERE a.kind='claude_code' AND a.revoked_at IS NULL"
        " AND (a.expires_at IS NULL OR a.expires_at > :now) AND (EXISTS (SELECT 1 FROM team_members m WHERE m.agent_id=a.id"
        " AND m.removed_at IS NULL) OR COALESCE(p.heartbeat_at,'') > :seen) ORDER BY a.id",
        {"now": queue._iso(now), "seen": queue._iso(now - timedelta(seconds=SEEN_S))},
    )
    return [r["id"] for r in rows if await queue.not_wakeable(db, r["id"])]
