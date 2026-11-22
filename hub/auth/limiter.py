"""Hook for the failed-auth limiter (implemented in hub/limits, TASK-006).

`current_agent` calls `check(ip)` before the token lookup and `fail(ip)` on every denial.
Until hub.limits provides `AuthFailureLimiter`, a no-op is used.
"""

from __future__ import annotations

import ipaddress
from typing import Literal, Protocol

from starlette.requests import HTTPConnection

AuditMode = Literal["audit", "summary", "skip"]


class AuthLimiter(Protocol):
    def check(self, key: str) -> int:
        """Seconds the caller must wait (0 = allowed). Non-zero -> HTTP 429 + Retry-After."""
        ...

    def fail(self, key: str) -> AuditMode:
        """Record a denied attempt. 'audit' = write the usual row, 'summary' = write one
        summary row for the window, 'skip' = write nothing (already blocking)."""
        ...


class NullLimiter:
    def check(self, key: str) -> int:
        return 0

    def fail(self, key: str) -> AuditMode:
        return "audit"


def make_limiter() -> AuthLimiter:
    try:
        from hub.limits.auth_failures import AuthFailureLimiter  # type: ignore[import-not-found]
    except ImportError:
        return NullLimiter()
    return AuthFailureLimiter()


def _is_loopback(host: str | None) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def client_ip(request: HTTPConnection) -> str:
    """Peer address; X-Forwarded-For is honoured only when the peer is loopback.

    Tailscale Serve and cloudflared both connect from 127.0.0.1. Anyone else could forge the
    header, so for a non-loopback peer it is ignored. Behind our proxy the rightmost entry is the
    address the proxy itself saw (earlier entries are client-supplied).
    """
    peer = request.client.host if request.client else "unknown"
    if _is_loopback(peer):
        xff = request.headers.get("x-forwarded-for", "")
        last = xff.split(",")[-1].strip() if xff else ""
        try:
            return str(ipaddress.ip_address(last)) if last else peer
        except ValueError:
            return peer
    return peer
