"""POST /v1/auth/introspect: internal token check for brain-mcp (needs `auth:introspect`)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db, require_scope
from hub.auth.tokens import hash_token, persona_barred_sql
from hub.db.conn import Database
from hub.db.util import now

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class Introspect(BaseModel):
    token: str
    # The resource the caller is serving (RFC 8707). None = a private listener: only audience-less
    # tokens are active. A token bound to an audience is active only for that very resource;
    # audience-less (static) tokens are active everywhere their tier allows.
    resource: str | None = None


@router.post("/introspect")
async def introspect(
    body: Introspect,
    ctx: AuthContext = Depends(require_scope("auth:introspect")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    row = await db.fetchone(
        "SELECT a.id, a.trust_tier, a.scopes, a.kind, t.audience, t.expires_at AS t_exp, t.revoked_at AS t_rev,"
        f" a.expires_at AS a_exp, a.revoked_at AS a_rev, {persona_barred_sql('a.id', 't.audience')} AS is_persona FROM tokens t"
        " JOIN agents a ON a.id = t.agent_id WHERE t.hash = ?",
        (hash_token(body.token),),
    )
    ts = now()
    active = (
        row is not None
        and not row["is_persona"]
        and not row["t_rev"]
        and not row["a_rev"]
        and not (row["t_exp"] and row["t_exp"] <= ts)
        and not (row["a_exp"] and row["a_exp"] <= ts)
        and (row["audience"] is None or row["audience"] == body.resource)
    )
    async with db.write() as c:
        await audit(
            c,
            ctx.agent_id,
            "auth.introspect",
            row["id"] if row else None,
            {"active": active},
        )
    if row is None or not active:
        return {"active": False}
    return {
        "active": True,
        "agent_id": row["id"],
        "kind": row["kind"],
        "tier": row["trust_tier"],
        "scopes": json.loads(row["scopes"]),
        "audience": row["audience"],
    }
