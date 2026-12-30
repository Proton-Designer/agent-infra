"""Send limits, global pause, and the per-IP failed-auth limiter."""

from __future__ import annotations

import os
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
TOOL_CALLS_PER_MIN = 120  # MCP tool calls of any kind, per agent (owner exempt)
REACTS_PER_MIN = 30  # emoji reactions, per agent (the same budget as sends)
ROOM_OPS_PER_MIN = 20  # create_room / invite / opening a new DM, per agent
HOP_LIMIT = max(
    2, int(os.environ.get("HUB_HOP_LIMIT", "6"))
)  # loop breaker; Ayman 2026-11-23: agents must be able to converse


# TASK-223 (Comms v2): behaviour changes are off unless set; the hop fix itself is a bug fix and always on
CHAINS = os.environ.get("HUB_COMMS_V2_CHAINS", "") in ("1", "true", "on")
CHAIN_IDLE_RESET_S = max(60, int(os.environ.get("HUB_CHAIN_IDLE_RESET_S", "1800")))
PAIR_LIMIT = max(
    0, int(os.environ.get("HUB_COMMS_V2_PAIR_LIMIT", "0"))
)  # 0 = off; the spec suggests 20
# PAIR-LIMIT-PROGRESS: only messages this recent (and newer than the last progress) count; whatever they finish, a chain of two
# stops at PAIR_CEILING messages in 24 h
PAIR_WINDOW_S = max(60, int(os.environ.get("HUB_PAIR_WINDOW_S", "3600")))
PAIR_CEILING = max(1, int(os.environ.get("HUB_PAIR_CEILING", "100")))
SCOPED_WAIT = os.environ.get("HUB_COMMS_V2_SCOPED_WAIT", "") in ("1", "true", "on")


def _budget(ctx: Any) -> str:
    """Whose budget a call spends. CHAT-PERSONAS: the door and its personas share one, so more names are not more throughput."""
    return getattr(ctx, "door_id", None) or ctx.agent_id


class Limits:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        agent_per_min: int = AGENT_SENDS_PER_MIN,
        room_per_min: int = ROOM_MSGS_PER_MIN,
        room_ops_per_min: int = ROOM_OPS_PER_MIN,
        tool_calls_per_min: int = TOOL_CALLS_PER_MIN,
        reacts_per_min: int = REACTS_PER_MIN,
    ) -> None:
        self.agent_sends = RateLimiter(agent_per_min, 60, clock)
        self.room_msgs = RateLimiter(room_per_min, 60, clock)
        self.room_ops = RateLimiter(room_ops_per_min, 60, clock)
        self.tool_calls = RateLimiter(tool_calls_per_min, 60, clock)
        self.reacts = RateLimiter(reacts_per_min, 60, clock)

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
    async def _refuse(
        self, db: Database, agent_id: str, target: str | None, scope: str, wait: float
    ) -> None:
        async with db.write() as c:
            await audit(
                c,
                agent_id,
                "limit.rate",
                target,
                {"scope": scope, "retry_after": round(wait, 1)},
                ok=False,
            )
        raise RateLimited(f"{scope} limit exceeded", wait)

    async def check_send(self, db: Database, ctx: Any, room_id: str) -> None:
        """Per-agent 30/min and per-room 120/min, all-or-nothing; audited on deny. The owner is
        never refused (a flood must not lock ayman out of the room), and isn't counted either."""
        if ctx.tier == "owner":
            return
        hit = acquire_all([(self.agent_sends, _budget(ctx)), (self.room_msgs, room_id)])
        if hit is not None:
            idx, wait = hit
            await self._refuse(db, ctx.agent_id, room_id, ("agent", "room")[idx], wait)

    async def check_react(self, db: Database, ctx: Any, room_id: str) -> None:
        """Per-agent 30/min for reactions (owner exempt, like sends); audited on deny."""
        if ctx.tier == "owner":
            return
        wait = self.reacts.try_acquire(_budget(ctx))
        if wait > 0:
            await self._refuse(db, ctx.agent_id, room_id, "react", wait)

    async def peek_send(self, db: Database, ctx: Any) -> None:
        """Refuse an exhausted sender early (before a DM room is created) without consuming."""
        if ctx.tier == "owner":
            return
        wait = self.agent_sends.retry_after(_budget(ctx))
        if wait > 0:
            await self._refuse(db, ctx.agent_id, None, "agent", wait)

    async def check_room_op(self, db: Database, ctx: Any, action: str) -> None:
        """Modest per-agent cap on create_room / invite / opening a DM (unbounded rows otherwise)."""
        if ctx.tier == "owner":
            return
        wait = self.room_ops.try_acquire(_budget(ctx))
        if wait > 0:
            await self._refuse(db, ctx.agent_id, action, "room_ops", wait)

    async def check_tool(self, db: Database, ctx: Any) -> None:
        """Per-agent budget across all MCP tools (reads, searches, long-polls): stops a connector
        from hammering the single writer. The owner is exempt."""
        if ctx.tier == "owner":
            return
        wait = self.tool_calls.try_acquire(_budget(ctx))
        if wait > 0:
            await self._refuse(db, ctx.agent_id, None, "tool_calls", wait)
