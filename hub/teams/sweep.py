# pyright: reportOptionalSubscript=false

"""Background sweep: retry unsent blocker notifications, fail silent provision runs (docs/80-agent-teams-api.md §5, §7)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from hub import alive, clockguard
from hub.gates import recorder
from hub.gates import service as gates
from hub.rules import hygiene
from hub.teams import (
    backup_told,
    blocked_clock,
    cardtruth,
    delivery,
    discipline,
    forgotten,
    leftovers,
    pipeline,
    provision,
    sleep,
)

log = logging.getLogger("hub.teams")


async def sweep_once(state: Any) -> bool:
    """False = a step that is caught here failed: the pass is not a good one."""
    from hub.delivery import brain_notices
    from hub.machines import vitals

    well = True
    try:  # first, and by itself: a step below that fails must not look like an absence of the hub; after a real one nobody is accused
        await vitals.gap(state.db, state)
    except Exception:
        log.exception("marking the sweep failed")
        well = False
    await delivery.sweep(
        state.db, state
    )  # TASK-210: send what waits, chase what is not acknowledged
    await pipeline.sweep_notifications(state.db, state)
    await provision.sweep_silent(state.db, state)
    await discipline.sweep(
        state.db, state
    )  # TASK-188: active member with no open pipeline task -> session-start line + team-page warning
    await hygiene.sweep(state.db, state)  # RULES.md: stale cards in progress, too many in flight
    await backup_told.sweep(state.db, state)
    await sleep.tell_loud(
        state.db, state
    )  # RM-6 part A: "now" said far more than by others: the lead is told
    await forgotten.sweep(
        state.db, state
    )  # HUB-WAIT-METRICS + CARD-TRUTH B7: a forgotten card in progress, a review with no verdict for a day: to the lead
    try:  # LEFTOVERS: projects that are finished, members that are gone, a drill overdue (off until HUB_LEFTOVERS)
        await leftovers.sweep(state.db, state)
    except Exception:
        log.exception("leftovers sweep failed")
        well = False
    await blocked_clock.sweep(
        state.db, state
    )  # a blocked card nobody looks at: whoever has the turn, then its lead (counting only until switched on)
    await cardtruth.backfill_titles(
        state.db
    )  # first: a card with a title in its message is never junk
    held = await clockguard.holds()  # the two steps below take things away by their age
    if not held:
        await cardtruth.archive_junk(
            state.db
        )  # CARD-TRUTH B6: a card with no title and no team for a week is archived
    if gates.ON:
        try:  # a member whose test runs do not reach the ledger; its own guard, as below
            await recorder.sweep(state.db, state)
        except Exception:
            log.exception("recorder sweep failed")
            well = False
    try:  # SELFTEST-SPLIT: an always-on machine silent for 5 minutes is told once; and once when it recovers. Its own guard: a raise here
        await vitals.sweep(state.db, state)  # must never skip the sweeps after it
        await vitals.sweep_services(
            state.db, state
        )  # CONNECTOR-RENAME: a core service down over 5 minutes
    except Exception:
        log.exception("machine vitals sweep failed")
        well = False
    try:
        await brain_notices.sweep(state.db, state)  # the Brain works again: said once it has lasted
    except Exception:
        log.exception("brain all-clear failed")
        well = False
    from hub.messages import attachments

    if not held:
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
