# pyright: reportOptionalSubscript=false

"""Background sweep: retry unsent blocker notifications, fail silent provision runs (docs/80-agent-teams-api.md §5, §7)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from hub.rules import hygiene
from hub.teams import delivery, discipline, forgotten, pipeline, provision

log = logging.getLogger("hub.teams")


async def sweep_once(state: Any) -> None:
    await delivery.sweep(
        state.db, state
    )  # TASK-210: send what waits, chase what is not acknowledged
    await pipeline.sweep_notifications(state.db, state)
    await provision.sweep_silent(state.db, state)
    await discipline.sweep(
        state.db, state
    )  # TASK-188: active member with no open pipeline task -> session-start line + team-page warning
    await hygiene.sweep(state.db, state)  # RULES.md: stale cards in progress, too many in flight
    await forgotten.sweep(
        state.db, state
    )  # HUB-WAIT-METRICS: a card in progress that nobody works on goes to its lead
    from hub.messages import attachments

    await attachments.sweep_pending(state.db, state.settings)  # TASK-165: uploads never sent


async def sweep_loop(state: Any, interval_s: float = 60.0) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            await sweep_once(state)
        except Exception:
            log.exception("teams sweep failed")
