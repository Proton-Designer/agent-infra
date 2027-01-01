"""FastAPI auth dependencies: Bearer token -> AuthContext, scope checks.

Every auth denial is written to audit_log (the same one over and over as a count: hub/auth/denials.py); successes only touch tokens.last_used_at (throttled).
Contract: wip/contract-auth.md.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from fastapi import Depends, HTTPException
from starlette.requests import HTTPConnection

from hub.auth.audit import audit
from hub.auth.denials import Denials
from hub.auth.limiter import AuthLimiter, NullLimiter, client_ip
from hub.auth.tokens import hash_token, in_seconds, persona_barred_sql
from hub.db.conn import Database
from hub.db.util import now

LAST_USED_THROTTLE_S = 60


@dataclass(frozen=True)
class AuthContext:
    agent_id: str
    kind: str
    tier: str
    lifecycle: str
    parent_id: str | None
    scopes: frozenset[str]
    token_id: str
    audience: str | None = None  # RFC 8707 resource this token was issued for (None = static)
    door_id: str | None = (
        None  # CHAT-PERSONAS: set when a call names a persona; the connector whose token it is
    )


def _unauthorized(message: str = "invalid or expired token") -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"code": "unauthorized", "message": message},
        headers={"WWW-Authenticate": "Bearer"},
    )


def get_db(request: HTTPConnection) -> Database:
    return request.app.state.db


def get_limiter(request: HTTPConnection) -> AuthLimiter:
    return getattr(request.app.state, "auth_limiter", None) or NullLimiter()


def limiter_key(request: HTTPConnection, token: str | None) -> str:
    """`<ip>|<sha256(token)[:16]>` when a token was presented, else the bare client ip."""
    ip = client_ip(request)
    return f"{ip}|{hash_token(token)[:16]}" if token else ip


def _check_limit(request: HTTPConnection, key: str) -> None:
    retry_after = get_limiter(request).check(key)
    if retry_after > 0:  # blocked: no lookup, no audit row (the limiter summarises)
        raise HTTPException(
            status_code=429,
            detail={"code": "rate_limited", "message": "too many failed attempts"},
            headers={"Retry-After": str(retry_after)},
        )


async def _deny(
    db: Database,
    request: HTTPConnection,
    reason: str,
    agent_id: str | None = None,
    *,
    fail: bool = True,
    token: str | None = None,
) -> None:
    """Audit a denial (with client ip), subject to the failed-auth limiter."""
    ip = client_ip(request)
    mode = get_limiter(request).fail(limiter_key(request, token)) if fail else "audit"
    if mode == "skip":
        return
    counted: Denials | None = getattr(request.app.state, "denials", None)
    if mode == "audit" and counted and not counted.own_row(agent_id, ip, request.url.path, reason):
        return
    detail: dict[str, str] = {"reason": reason, "ip": ip}
    action = "auth.deny" if mode == "audit" else "auth.deny_suppressed"
    async with db.write() as c:
        await audit(c, agent_id, action, request.url.path, detail)


async def current_agent(request: HTTPConnection, db: Database = Depends(get_db)) -> AuthContext:
    """Bearer token from the Authorization header."""
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        _check_limit(request, limiter_key(request, None))
        await _deny(db, request, "missing_or_malformed_header")
        raise _unauthorized("missing bearer token")
    return await authenticate_token(request, db, token)


async def authenticate_token(
    request: HTTPConnection,
    db: Database,
    token: str,
    audiences: tuple[str | None, ...] = (None,),
) -> AuthContext:
    """Validate a presented token (header bearer, dashboard cookie, ...): audited, limited.

    `audiences` is what THIS endpoint accepts: the private endpoints take only audience-less
    (static) tokens; the public endpoint takes static ones and those issued for its resource URL.
    An audience-bound token presented anywhere else is refused (RFC 8707, MCP authorization spec)."""
    _check_limit(request, limiter_key(request, token))
    row = await db.fetchone(
        "SELECT t.id AS token_id, t.audience AS t_aud, t.expires_at AS t_exp, t.last_used_at AS t_used, t.revoked_at AS t_rev,"
        " a.id AS agent_id, a.kind, a.trust_tier, a.lifecycle, a.parent_id, a.scopes,"
        f" a.expires_at AS a_exp, a.revoked_at AS a_rev, {persona_barred_sql('a.id', 't.audience')} AS is_persona"
        " FROM tokens t JOIN agents a ON a.id = t.agent_id WHERE t.hash = ?",
        (hash_token(token),),
    )
    if row is None:
        await _deny(db, request, "unknown_token", token=token)
        raise _unauthorized()
    ts = now()
    reason = None
    if row["is_persona"]:
        reason = "persona_token"  # PERSONA-TOKEN: a persona speaks through its connector's token, or one for the address the owner gave it
    elif row["t_rev"] or row["a_rev"]:
        reason = "revoked"
    elif (row["t_exp"] and row["t_exp"] <= ts) or (row["a_exp"] and row["a_exp"] <= ts):
        reason = "expired"
    elif row["t_aud"] not in audiences:
        reason = "audience_mismatch"
    if reason:
        await _deny(db, request, reason, row["agent_id"], token=token)
        raise _unauthorized()
    # Throttled: at most one write per token per minute (per-tool-call audit comes later).
    if row["t_used"] is None or row["t_used"] <= in_seconds(-LAST_USED_THROTTLE_S):
        async with db.write() as c:
            await c.execute("UPDATE tokens SET last_used_at=? WHERE id=?", (ts, row["token_id"]))
    return AuthContext(
        agent_id=row["agent_id"],
        kind=row["kind"],
        tier=row["trust_tier"],
        lifecycle=row["lifecycle"],
        parent_id=row["parent_id"],
        scopes=frozenset(json.loads(row["scopes"])),
        token_id=row["token_id"],
        audience=row["t_aud"],
    )


def require_scope(scope: str) -> Callable[..., Awaitable[AuthContext]]:
    async def dep(
        request: HTTPConnection,
        principal: AuthContext = Depends(current_agent),
        db: Database = Depends(get_db),
    ) -> AuthContext:
        if scope not in principal.scopes:
            await _deny(db, request, f"missing_scope:{scope}", principal.agent_id, fail=False)
            raise HTTPException(
                status_code=403,
                detail={"code": "forbidden", "message": f"requires scope {scope}"},
            )
        return principal

    return dep
