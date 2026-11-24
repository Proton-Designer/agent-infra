"""Identities for team members, created by the team provisioner (scope `hub:provision`, tier local, NO admin).
The provisioner may create ONLY claude_code/local agents whose id starts with an existing team slug and whose scopes are a
subset of MEMBER_SCOPES; it may rotate or revoke only agents it created itself."""

from __future__ import annotations

from typing import Any

from hub.agents import service
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.rooms.errors import HubError

MEMBER_SCOPES = frozenset({"hub:read", "hub:send", "hub:rooms", "hub:tasks", "hub:directives"})
REFUSED_FIELDS = ("wake", "agent_card", "contact_policy")


def is_provisioner(ctx: AuthContext) -> bool:
    """hub:provision, and not an admin (admins use the ordinary rules). Only the owner and local tiers can hold the scope."""
    return (
        "hub:provision" in ctx.scopes
        and "admin" not in ctx.scopes
        and ctx.tier in ("owner", "local")
    )


async def _deny(db: Database, ctx: AuthContext, target: str, reason: str) -> HubError:
    async with db.write() as c:
        await audit(
            c, ctx.agent_id, "auth.deny", target, {"reason": f"provision:{reason}"}, ok=False
        )
    return HubError(403, {"code": "forbidden", "message": f"hub:provision refuses this: {reason}"})


async def create_agent(
    db: Database, ctx: AuthContext, body: dict[str, Any], *, wake_policy: Any = None
) -> dict[str, Any]:
    aid = str(body.get("id", ""))
    if body.get("kind") != "claude_code":
        raise await _deny(db, ctx, aid, "kind must be claude_code")
    if body.get("tier", "local") != "local":
        raise await _deny(db, ctx, aid, "tier must be local")
    scopes = body.get("scopes")
    if not isinstance(scopes, list) or not set(scopes) <= MEMBER_SCOPES:
        raise await _deny(db, ctx, aid, f"scopes must be a subset of {sorted(MEMBER_SCOPES)}")
    for f in REFUSED_FIELDS:
        if body.get(f):
            raise await _deny(db, ctx, aid, f"{f} cannot be set by the provisioner")
    teams = await db.fetchall("SELECT id FROM teams WHERE status != 'archived'")
    if not any(aid.startswith(t["id"] + "-") for t in teams):
        raise await _deny(db, ctx, aid, "id must start with the slug of an existing team")
    try:
        c = await service.create_permanent(
            db, ctx.agent_id, id=aid, kind="claude_code", tier="local", scopes=scopes,
            display_name=body.get("display_name"), machine=body.get("machine"), wake_policy=wake_policy,
            created_by=ctx.agent_id,
        )  # fmt: skip
    except service.AgentError as e:
        raise HubError(e.status, {"code": e.code, "message": e.message}) from e
    return {"id": c.id, "token": c.token}


async def may_manage(db: Database, ctx: AuthContext, agent_id: str) -> bool:
    """A provisioner may rotate/revoke only agents it created."""
    r = await db.fetchone("SELECT created_by FROM agents WHERE id=?", (agent_id,))
    return r is not None and r["created_by"] == ctx.agent_id
