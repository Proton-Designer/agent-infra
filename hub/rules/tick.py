"""The minute tick: schedules open and close, then whoever's rules changed gets its one notice (team membership and
expiring switches included, not only edits)."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from hub.rules import service

log = logging.getLogger("hub.rules")


async def once(state: Any) -> None:
    await service.reconcile(state.db)
    await service.refresh_notices(state.db, state.notifier)


async def loop(state: Any) -> None:
    while True:
        try:
            await once(state)
        except Exception:
            log.exception("rules tick failed")
        await asyncio.sleep(60.5 - time.time() % 60)  # just after each wall-clock minute
