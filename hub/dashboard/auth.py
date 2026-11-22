"""Owner-only dashboard auth.

Two ways in, both resolving to the owner (`ayman`, owner tier, `admin` scope):
1. Tailscale Serve identity header, only when HUB_OWNER_TAILSCALE_LOGIN is set, the login
   matches it, the immediate peer is loopback (Serve is a local proxy) and the request did not
   come through Cloudflare/Funnel (those pass client-supplied headers through from 127.0.0.1).
2. A cookie carrying a short-lived `ayman` bearer token created by `hub dashboard-login`.
Anything else: 401 (nothing presented) or 403 (a valid non-owner identity). All audited.
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

from fastapi import HTTPException, Request

from hub.auth import scopes as sc
from hub.auth.audit import audit
from hub.auth.deps import AuthContext, authenticate_token, get_db
from hub.auth.limiter import client_ip
from hub.config import Settings

COOKIE = "hub_session"
COOKIE_TTL_S = 12 * 3600
# Headers that prove the request crossed a public proxy: never honour identity headers then.
PUBLIC_PROXY_HEADERS = ("cf-connecting-ip", "cf-ray", "cf-visitor", "tailscale-funnel-request")

OWNER_CTX = AuthContext(
    agent_id="ayman",
    kind="human",
    tier="owner",
    lifecycle="permanent",
    parent_id=None,
    scopes=frozenset(sc.ALL_SCOPES),
    token_id="tailscale-header",
)


def _peer_is_loopback(request: Request) -> bool:
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def header_login(request: Request) -> str | None:
    """The Tailscale login to trust, or None if header auth does not apply to this request."""
    settings: Settings = request.app.state.settings
    login = request.headers.get("tailscale-user-login", "").strip()
    if not settings.owner_tailscale_login or not login:
        return None
    if not _peer_is_loopback(request):
        return None
    if any(h in request.headers for h in PUBLIC_PROXY_HEADERS):
        return None
    if login.lower() != settings.owner_tailscale_login.lower():
        return None
    return login


async def _audit_deny(request: Request, reason: str, agent_id: str | None = None) -> None:
    async with get_db(request).write() as c:
        await audit(
            c, agent_id, "dashboard.deny", request.url.path,
            {"reason": reason, "ip": client_ip(request)},
        )  # fmt: skip


async def owner(request: Request) -> AuthContext:
    """Dependency: the owner, or HTTPException 401/403."""
    if header_login(request):
        return OWNER_CTX
    token = request.cookies.get(COOKIE)
    if not token:
        await _audit_deny(request, "no_credentials")
        raise HTTPException(401, detail={"code": "unauthorized", "message": "login required"})
    ctx = await authenticate_token(request, get_db(request), token)  # 401 + audit if bad
    return await require_owner(request, ctx)


async def require_owner(request: Request, ctx: AuthContext) -> AuthContext:
    if ctx.tier != "owner" or "admin" not in ctx.scopes:
        await _audit_deny(request, "not_owner", ctx.agent_id)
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
