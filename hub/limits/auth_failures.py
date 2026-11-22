"""Failed-auth limiter, plugged into hub/auth/limiter.py (`make_limiter`).

Keys: the call site passes either a bare client address (`"203.0.113.9"`) or
`"<ip>|<sha256(token)[:16]>"`. Two budgets:
  * per (ip, token) key: 10 failures/min. One client retrying a bad token can't affect any other
    token coming from the same address, so a valid token still works after 15 bad ones.
  * per ip: a coarse cap at 10x that (100/min) against spraying many different bad tokens.
A bare-ip key is only subject to the coarse cap. Direct loopback peers (127.0.0.1 / ::1 with no
X-Forwarded-For, which `client_ip` reports as the loopback address) are exempt entirely: local
clients (hub-node, brain-mcp, the CLI, ayman) must never be locked out by a sibling's bad token.

check(key) -> seconds to wait (0 = allowed); fail(key) -> 'audit' | 'summary' | 'skip': how the
caller should audit the denial. The failure that trips a budget carries one summary row per
window; later ones are skipped so garbage tokens cannot grow audit_log without bound."""

from __future__ import annotations

import ipaddress
import time
from collections.abc import Callable
from typing import Literal

from hub.limits.ratelimit import RateLimiter

AuditMode = Literal["audit", "summary", "skip"]
FAILS_PER_KEY = 10
IP_CAP_MULTIPLIER = 10
WINDOW_S = 60.0
MAX_KEYS = 10_000


def _split(key: str) -> tuple[str, str | None]:
    ip, sep, tok = key.partition("|")
    return ip, (tok if sep else None)


def _loopback(ip: str) -> bool:
    try:
        return ipaddress.ip_address(ip).is_loopback
    except ValueError:
        return ip == "localhost"


class AuthFailureLimiter:
    def __init__(
        self,
        limit: int = FAILS_PER_KEY,
        window_s: float = WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
        ip_cap: int | None = None,
    ) -> None:
        self._per_key = RateLimiter(limit, window_s, clock)
        self._per_ip = RateLimiter(
            ip_cap if ip_cap is not None else limit * IP_CAP_MULTIPLIER, window_s, clock
        )
        self._clock, self._window = clock, window_s
        self._summarized: dict[str, float] = {}

    def _budgets(self, key: str) -> list[tuple[RateLimiter, str]]:
        ip, tok = _split(key)
        out = [(self._per_ip, ip)]
        if tok is not None:
            out.append((self._per_key, key))
        return out

    def check(self, key: str) -> int:
        ip, _ = _split(key)
        if _loopback(ip):
            return 0
        wait = max(rl.retry_after(k) for rl, k in self._budgets(key))
        return 0 if wait <= 0 else max(1, int(wait + 0.999))

    def fail(self, key: str) -> AuditMode:
        ip, _ = _split(key)
        if _loopback(ip):
            return "audit"
        budgets = self._budgets(key)
        for rl, k in budgets:
            rl.hit(k)
        if all(rl.retry_after(k) <= 0 for rl, k in budgets):
            return "audit"
        # Blocked now. Callers stop calling fail() once check() returns 429, so the failure that
        # trips a budget carries the one summary row for the window; later ones are skipped.
        now = self._clock()
        if len(self._summarized) > MAX_KEYS:
            self._summarized = {k: t for k, t in self._summarized.items() if t > now - self._window}
        if self._summarized.get(key, -1e18) <= now - self._window:
            self._summarized[key] = now
            return "summary"
        return "skip"
