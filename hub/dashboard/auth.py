"""Owner-only dashboard auth.

One way in: a cookie carrying a short-lived `ayman` bearer token made by `hub dashboard-login`.
There is deliberately no identity-header path (e.g. Tailscale-User-Login): every local process,
including agent sessions with a shell, can reach 127.0.0.1 and send any header, whereas the token
is something they do not hold. 401 = nothing presented, 403 = a valid non-owner identity.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, authenticate_token, get_db, get_limiter, limiter_key
from hub.auth.limiter import client_ip

COOKIE = "hub_session"
COOKIE_TTL_S = 12 * 3600


def _peer_is_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


async def _audit_deny(
    request: Request, reason: str, agent_id: str | None = None, token: str | None = None
) -> None:
    """Denials of a presented identity go through the failed-auth limiter like API denials."""
    mode = get_limiter(request).fail(limiter_key(request, token))
    if mode == "skip":
        return
    action = "dashboard.deny" if mode == "audit" else "dashboard.deny_suppressed"
    async with get_db(request).write() as c:
        await audit(
            c, agent_id, action, request.url.path, {"reason": reason, "ip": client_ip(request)}
        )


async def owner(request: Request) -> AuthContext:
    """Dependency: the owner, or HTTPException 401/403."""
    token = request.cookies.get(COOKIE)
    if not token:
        # Not a failed attempt and not audited: it is just a visitor without a cookie.
        raise HTTPException(401, detail={"code": "unauthorized", "message": "login required"})
    ctx = await authenticate_token(request, get_db(request), token)  # 401/429 + audit if bad
    return await require_owner(request, ctx, token)


async def require_owner(
    request: Request, ctx: AuthContext, token: str | None = None
) -> AuthContext:
    if ctx.tier != "owner" or "admin" not in ctx.scopes:
        await _audit_deny(request, "not_owner", ctx.agent_id, token)
        raise HTTPException(403, detail={"code": "forbidden", "message": "owner only"})
    return ctx


def check_csrf(request: Request, *, htmx: bool = True) -> None:
    """State-changing POSTs: same-origin Origin if sent, and an htmx header (a cross-site form
    cannot set custom headers). SameSite=Strict on the cookie is the first line of defence."""
    origin = request.headers.get("origin")
    if origin and urlparse(origin).netloc != request.headers.get("host", ""):
        raise HTTPException(403, detail={"code": "csrf", "message": "cross-origin request"})
    if htmx and request.headers.get("hx-request") != "true":
        raise HTTPException(403, detail={"code": "csrf", "message": "missing HX-Request header"})
