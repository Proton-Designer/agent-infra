"""In-memory sliding-window rate limiter (docs/50 section 6). Single process, so no locking:
all calls run on the event loop. Clock is injectable for tests."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Callable, Iterable


class RateLimiter:
    def __init__(
        self,
        limit: int,
        window_s: float,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        self.limit, self.window_s, self.clock, self.max_keys = limit, window_s, clock, max_keys
        self._hits: dict[str, deque[float]] = {}

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._hits.get(key)
        if q is None:
            q = self._hits[key] = deque()
            if len(self._hits) > self.max_keys:
                self._gc(now)
        while q and q[0] <= now - self.window_s:
            q.popleft()
        return q

    def _gc(self, now: float) -> None:
        for k in [k for k, q in self._hits.items() if not q or q[-1] <= now - self.window_s]:
            del self._hits[k]

    def retry_after(self, key: str) -> float:
        """Seconds until `key` may act again; 0 if it may now. Does not consume."""
        now = self.clock()
        q = self._prune(key, now)
        if len(q) < self.limit:
            return 0.0
        return q[0] + self.window_s - now

    def hit(self, key: str) -> None:
        now = self.clock()
        self._prune(key, now).append(now)

    def try_acquire(self, key: str) -> float:
        """Consume one slot. Returns 0 on success, else retry_after seconds (nothing consumed)."""
        wait = self.retry_after(key)
        if wait == 0.0:
            self.hit(key)
        return wait

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._hits.clear()
        else:
            self._hits.pop(key, None)


def acquire_all(checks: Iterable[tuple[RateLimiter, str]]) -> tuple[int, float] | None:
    """All-or-nothing across limiters: if any is exhausted consume none and return
    (index, retry_after) of the first exhausted; else consume one from each and return None."""
    checks = list(checks)
    for i, (rl, key) in enumerate(checks):
        wait = rl.retry_after(key)
        if wait > 0:
            return i, wait
    for rl, key in checks:
        rl.hit(key)
    return None
