"""The minute tick: schedules open and close, then whoever's rules changed gets its one notice (team membership and
expiring switches included, not only edits)."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from hub import alive
from hub.limits.manager import Limits
from hub.rules import service

log = logging.getLogger("hub.rules")


async def once(state: Any) -> None:
    await service.reconcile(state.db)
    await service.refresh_notices(state.db, state.notifier)
    await end_quiet(state)


async def end_quiet(state: Any) -> None:
    """Whoever is no longer quiet and was owed a wake gets one, decided from what is unread now: by the dispatcher's normal
    path, and by the bridge that rings for it. Nothing was held in memory, so a restart in between changes nothing.
    A paused hub wakes nobody: who is owed a wake stays listed for the first tick after the owner resumes."""
    if await Limits.is_paused(state.db):
        return
    for agent_id in await service.quiet_over(state.db):
        try:
            dispatcher = getattr(state, "wake", None)
            enabled = getattr(getattr(state, "settings", None), "wake_enabled", True)
            if dispatcher is not None and enabled:
                await dispatcher.wake_unread(agent_id)
            for bell in list(state.db.__dict__.get("bells", [])):
                await bell.quiet_ended(agent_id)
        except Exception:
            log.exception("rules: could not wake %s after its quiet time", agent_id)
            continue  # still listed: the next tick tries again
        await service.quiet_done(state.db, agent_id)


async def loop(state: Any) -> None:
    while True:
        try:
            await once(state)
            alive.beat()
        except Exception:
            log.exception("rules tick failed")
        await asyncio.sleep(60.5 - time.time() % 60)  # just after each wall-clock minute
