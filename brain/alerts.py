"""The indexer's own alarms: Google rejected its sign-in, or polling keeps failing, and then that it works again.

They go to Ayman through the hub (`POST /v1/brain/notices`, docs/runbooks/brain-hub.md). The indexer sends a kind and a number:
the words are fixed on the hub, and no note title, path, id or error text goes with them. The hub tells him once per outage, so
saying it again while it lasts is harmless: an alarm is repeated at most once an hour, and one the hub did not take is said again
at the next failure.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Protocol

log = logging.getLogger("brain.alerts")

REPEAT_S = 3600.0
FAILURES_BEFORE_ALERT = 3


class AlertSink(Protocol):
    async def notice(self, kind: str, numbers: dict[str, float], ids: list[str]) -> bool:
        """Ask the hub to tell Ayman. False = not delivered."""
        ...


class Alerts:
    def __init__(
        self,
        sink: AlertSink,
        clock: Callable[[], float] = time.monotonic,
        repeat_s: float = REPEAT_S,
        failures_before_alert: int = FAILURES_BEFORE_ALERT,
    ) -> None:
        self.sink, self.clock = sink, clock
        self.repeat_s, self.threshold = repeat_s, failures_before_alert
        self._last: dict[str, float] = {}  # kind -> when the hub last took it
        # the hub may hold an alarm from before this process started (`brain auth`, then a restart): the first good poll ends it
        self._to_end = True

    async def _notice(self, kind: str, value: int) -> bool:
        try:
            return await self.sink.notice(kind, {"value": value}, [])
        except Exception:  # an alarm must never break the indexer loop
            log.warning("alarm failed to send", exc_info=False)
            return False

    async def _alarm(self, kind: str, value: int) -> None:
        self._to_end = True
        now = self.clock()
        last = self._last.get(kind)
        if last is not None and now - last < self.repeat_s:
            return
        if await self._notice(kind, value):
            self._last[kind] = now

    async def auth_expired(self) -> None:
        await self._alarm("auth_expired", 1)

    async def poll_failed(self, in_a_row: int) -> None:
        if in_a_row >= self.threshold:
            await self._alarm("polling_failed", in_a_row)

    async def say(self, kind: str, value: int) -> bool:
        """A notice that is no outage (brain/refill.py); the hub tells each kind once a week."""
        return await self._notice(kind, value)

    async def recovered(self) -> None:
        """Called after every good poll; asks the hub to end its alarm until the hub has taken that."""
        self._last.clear()
        if self._to_end and await self._notice("recovered", 0):
            self._to_end = False
