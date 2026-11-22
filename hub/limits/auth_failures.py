"""Per-IP failed-auth limiter, plugged into hub/auth/limiter.py (`make_limiter`).

check(ip) -> seconds to wait (0 = allowed); fail(ip) -> how the caller should audit the denial:
'audit' (normal row) while under the limit, one 'summary' row for the failure that trips the
limit in a window, then 'skip' so garbage tokens cannot grow audit_log without bound."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Literal

from hub.limits.ratelimit import RateLimiter

AuditMode = Literal["audit", "summary", "skip"]
FAILS_PER_WINDOW = 10
WINDOW_S = 60.0


class AuthFailureLimiter:
    def __init__(
        self,
        limit: int = FAILS_PER_WINDOW,
        window_s: float = WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._rl = RateLimiter(limit, window_s, clock)
        self._clock, self._window = clock, window_s
        self._summarized: dict[str, float] = {}  # ip -> time the summary row was granted

    def check(self, key: str) -> int:
        wait = self._rl.retry_after(key)
        return 0 if wait <= 0 else max(1, int(wait + 0.999))

    def fail(self, key: str) -> AuditMode:
        self._rl.hit(key)
        if self._rl.retry_after(key) <= 0:
            return "audit"
        # Blocked now. Callers stop calling fail() once check() returns 429, so the failure that
        # trips the limit carries the one summary row for the window; later ones are skipped.
        if self._summarized.get(key, -1e18) <= self._clock() - self._window:
            self._summarized[key] = self._clock()
            return "summary"
        return "skip"
