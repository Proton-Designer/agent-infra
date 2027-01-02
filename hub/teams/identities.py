"""Identities for team members, created by the team provisioner (scope `hub:provision`, tier local, NO admin).
The provisioner may create ONLY claude_code/local agents whose id starts with an existing team slug and whose scopes are a
subset of MEMBER_SCOPES; it may rotate or revoke only agents it created itself."""

from __future__ import annotations

import json
from typing import Any

from hub.agents import service
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.rooms.errors import HubError

MEMBER_SCOPES = frozenset({"hub:read", "hub:send", "hub:rooms", "hub:tasks", "hub:directives"})
REFUSED_FIELDS = ("wake", "agent_card", "contact_policy")
WORKER_SCOPES = frozenset({"hub:read", "hub:send", "hub:tasks"})


def role_scopes(role_key: str) -> frozenset[str]:
    """What the provisioner gives a role (the same two sets as hub_teams.spec)."""
    return MEMBER_SCOPES if role_key in ("lead", "manager") else WORKER_SCOPES


async def rescope(c: Any, actor: str, agent_id: str, role_key: str) -> None:
    """A member's role changed: its identity gets the new role's scopes, in the caller's transaction. Only an identity the team
    provisioner made and that still holds one of its two role sets: an adopted member's own, or a hand-edited one, is left alone."""
    async with c.execute(
        "SELECT a.scopes, p.scopes AS maker FROM agents a JOIN agents p ON p.id=a.created_by"
        " WHERE a.id=? AND a.revoked_at IS NULL AND a.kind='claude_code' AND a.trust_tier='local'",
        (agent_id,),
    ) as cur:
        r = await cur.fetchone()
    if r is None or "hub:provision" not in json.loads(r["maker"]):
        return
    have, want = frozenset(json.loads(r["scopes"])), role_scopes(role_key)
    if have == want or have not in (MEMBER_SCOPES, WORKER_SCOPES):
        return
    await c.execute("UPDATE agents SET scopes=? WHERE id=?", (json.dumps(sorted(want)), agent_id))
    await audit(
        c, actor, "agent.grant" if want > have else "agent.revoke_scope", agent_id,
        {"scopes": sorted(want ^ have), "why": f"role {role_key}"},
    )  # fmt: skip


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
    reserved = await db.fetchone(
        "SELECT m.team_id FROM team_members m JOIN teams t ON t.id=m.team_id AND t.status!='archived'"
        " WHERE m.agent_id=? AND m.removed_at IS NULL",
        (aid,),
    )
    # one that moved here or was brought back keeps its id (hub.teams.moves): the host then gets "exists" and takes it over
    known = await db.fetchone("SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (aid,))
    if reserved is None or not (known or aid.startswith(reserved["team_id"] + "-")):
        raise await _deny(
            db,
            ctx,
            aid,
            "id must be a reserved member of an existing team (and start with its slug)",
        )
    # a host's supervisor makes identities for ITS OWN machine's teams only (the MacBook's cannot reserve a Mini member)
    me = await db.fetchone("SELECT machine FROM agents WHERE id=?", (ctx.agent_id,))
    team = await db.fetchone("SELECT host FROM teams WHERE id=?", (reserved["team_id"],))
    mine = me["machine"] if me else None
    if not mine or not team or team["host"] != mine or body.get("machine") not in (None, mine):
        raise await _deny(db, ctx, aid, "this supervisor serves another machine")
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
    """A provisioner may rotate/revoke only agents it created. A target that does not exist raises 404 (the provisioner
    already knows the member ids it reserved; teardown treats 404 as already gone), one it did not create stays 403."""
    r = await db.fetchone("SELECT created_by FROM agents WHERE id=?", (agent_id,))
    if r is None:
        raise HubError(404, {"code": "not_found", "message": "no such agent"})
    return r["created_by"] == ctx.agent_id
