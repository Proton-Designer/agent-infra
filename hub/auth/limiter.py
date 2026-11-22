"""Hook for the failed-auth limiter (implemented in hub/limits, TASK-006).

`current_agent` calls `check(ip)` before the token lookup and `fail(ip)` on every denial.
Until hub.limits provides `AuthFailureLimiter`, a no-op is used.
"""

from __future__ import annotations

import ipaddress
from collections.abc import Iterable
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


# Headers that exist only because a reverse proxy / tunnel put them there. tailscaled (Serve AND
# Funnel) and cloudflared both connect from 127.0.0.1, so the peer address proves nothing; these
# prove the request did NOT originate on this machine. Tailscale (ipn/ipnlocal/serve.go) sets
# X-Forwarded-For / -Host / -Proto on every proxied request and, for Funnel, also
# `Tailscale-Funnel-Request: ?1`; it strips client-supplied copies of its own identity headers.
PROXY_HEADERS = frozenset(
    {
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-proto",
        "forwarded",
        "x-real-ip",
        "true-client-ip",
        "cf-connecting-ip",
        "cf-ray",
        "tailscale-funnel-request",
        "tailscale-user-login",
    }
)
PROXIED_UNKNOWN = "proxied-unknown"  # client_ip of a proxied request whose origin we cannot name


def is_proxied(header_names: Iterable[str | bytes]) -> bool:
    """True if any header name (any case) is one only a proxy/tunnel adds."""
    return any(
        (n.decode("latin-1") if isinstance(n, bytes) else n).lower() in PROXY_HEADERS
        for n in header_names
    )


def client_ip(request: HTTPConnection) -> str:
    """The originating address, never a trusted loopback for proxied traffic.

    A direct loopback peer (no proxy headers) is local: itself. A loopback peer WITH proxy headers
    is tailscaled / cloudflared relaying a remote client: the rightmost X-Forwarded-For entry (the
    address the proxy itself saw; earlier ones are client-supplied) if it is a real non-loopback
    address, else PROXIED_UNKNOWN. Either way it is never reported as loopback, so a tunnelled or
    funnelled request can never be exempted as "local" (auth-failure limiter, host rules). A
    non-loopback peer cannot be a proxy of ours: its headers are ignored.
    """
    peer = request.client.host if request.client else "unknown"
    if not _is_loopback(peer):
        return peer
    if not is_proxied(request.headers.keys()):
        # the public app has no legitimate direct local caller: no loopback exemption there (it
        # marks its requests; see hub.public.app)
        return PROXIED_UNKNOWN if request.scope.get("hub_untrusted_loopback") else peer
    xff = request.headers.get("x-forwarded-for", "")
    last = xff.split(",")[-1].strip() if xff else ""
    try:
        addr = ipaddress.ip_address(last) if last else None
    except ValueError:
        addr = None
    if addr is None or addr.is_loopback or addr.is_unspecified:
        return PROXIED_UNKNOWN
    return str(addr)
    return peer
