# pyright: reportOptionalSubscript=false

"""Background sweep: retry unsent blocker notifications, fail silent provision runs (docs/80-agent-teams-api.md §5, §7)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from hub import alive
from hub.rules import hygiene
from hub.teams import cardtruth, delivery, discipline, forgotten, pipeline, provision

log = logging.getLogger("hub.teams")


async def sweep_once(state: Any) -> bool:
    """False = a step that is caught here failed: the pass is not a good one."""
    well = True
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
    )  # HUB-WAIT-METRICS + CARD-TRUTH B7: a forgotten card in progress, a review with no verdict for a day: to the lead
    await cardtruth.backfill_titles(
        state.db
    )  # first: a card with a title in its message is never junk
    await cardtruth.archive_junk(
        state.db
    )  # CARD-TRUTH B6: a card with no title and no team for a week is archived
    from hub.machines import vitals

    try:  # SELFTEST-SPLIT: a machine silent for an hour is told at once, once; and once when it recovers. Its own guard: a raise here
        await vitals.sweep(state.db, state)  # must never skip the sweeps after it
        await vitals.sweep_services(
            state.db, state
        )  # CONNECTOR-RENAME: a core service down over 5 minutes
    except Exception:
        log.exception("machine vitals sweep failed")
        well = False
    from hub.messages import attachments

    await attachments.sweep_pending(state.db, state.settings)  # TASK-165: uploads never sent
    return well


async def sweep_loop(state: Any, interval_s: float = 60.0) -> None:
    while True:
        await asyncio.sleep(interval_s)
        try:
            if await sweep_once(state):
                alive.beat()
        except Exception:
            log.exception("teams sweep failed")
