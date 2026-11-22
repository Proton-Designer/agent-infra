"""Send limits, global pause, and the per-IP failed-auth limiter."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.limits.ratelimit import RateLimiter, acquire_all
from hub.rooms.errors import HubError, RateLimited

AGENT_SENDS_PER_MIN = 30
ROOM_MSGS_PER_MIN = 120
HOP_LIMIT = 6


class Limits:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        agent_per_min: int = AGENT_SENDS_PER_MIN,
        room_per_min: int = ROOM_MSGS_PER_MIN,
    ) -> None:
        self.agent_sends = RateLimiter(agent_per_min, 60, clock)
        self.room_msgs = RateLimiter(room_per_min, 60, clock)

    # --- global pause (persisted in hub_state) -------------------------------------------
    @staticmethod
    async def is_paused(db: Database) -> bool:
        row = await db.fetchone("SELECT value FROM hub_state WHERE key='paused'")
        return row is not None and row["value"] == "1"

    async def guard_paused(self, db: Database, ctx: Any) -> None:
        """While paused every send is rejected except from the owner (`ayman`)."""
        if ctx.tier != "owner" and await self.is_paused(db):
            async with db.write() as c:
                await audit(c, ctx.agent_id, "limit.paused", None, None, ok=False)
            raise HubError(
                503,
                {"code": "paused", "message": "hub is paused; only ayman can send"},
                headers={"Retry-After": "60"},
            )

    @staticmethod
    async def set_paused(db: Database, actor: str, paused: bool) -> None:
        async with db.write() as c:
            await c.execute(
                "UPDATE hub_state SET value=?, updated_at=?, updated_by=? WHERE key='paused'",
                ("1" if paused else "0", now(), actor),
            )
            await audit(c, actor, "admin.pause" if paused else "admin.resume", None, None)

    # --- send rate limits ------------------------------------------------------------------
    async def check_send(self, db: Database, agent_id: str, room_id: str) -> None:
        """Per-agent 30/min and per-room 120/min, all-or-nothing; audited on deny."""
        hit = acquire_all([(self.agent_sends, agent_id), (self.room_msgs, room_id)])
        if hit is None:
            return
        idx, wait = hit
        scope = ("agent", "room")[idx]
        async with db.write() as c:
            await audit(
                c,
                agent_id,
                "limit.rate",
                room_id,
                {"scope": scope, "retry_after": round(wait, 1)},
                ok=False,
            )
        raise RateLimited(f"{scope} send limit exceeded", wait)
