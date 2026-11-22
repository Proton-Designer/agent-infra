"""#ops alerts for the indexer: Google credentials rejected, indexer red, recovered.

Alert text is generic on purpose (error classes and counts, never note titles, paths or ids): `#ops`
is read by every hub agent. Debounced: one alert per episode, repeated at most once an hour while
the problem lasts, and a single "recovered" message when it ends.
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
    async def alert(self, text: str) -> None:
        """Post to `#ops`. Must never raise."""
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
        self._last: dict[str, float] = {}  # alert key -> when it was last sent

    async def _send(self, key: str, text: str) -> None:
        now = self.clock()
        last = self._last.get(key)
        if last is not None and now - last < self.repeat_s:
            return
        self._last[key] = now
        try:
            await self.sink.alert(text)
        except Exception:  # an alert must never break the indexer loop
            log.warning("alert failed to send", exc_info=False)

    async def auth_expired(self) -> None:
        await self._send(
            "auth",
            "brain-indexer: Google credentials were rejected (revoked or expired). "
            "Indexing is stopped; run `brain auth` on the Mini.",
        )

    async def poll_failed(self, error: str, in_a_row: int) -> None:
        if in_a_row >= self.threshold:
            await self._send(
                "red", f"brain-indexer: polling is failing ({error}, {in_a_row} in a row)."
            )

    async def recovered(self) -> None:
        if not self._last:
            return
        self._last.clear()
        try:
            await self.sink.alert("brain-indexer: recovered, indexing again.")
        except Exception:
            log.warning("alert failed to send", exc_info=False)
