"""/v1/agents endpoints (docs/20 §7)."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from hub.agents import passport, profile, service
from hub.agents.service import AgentError
from hub.auth.audit import audit
from hub.auth.deps import AuthContext, current_agent, get_db, require_scope
from hub.auth.deps import _deny as deps_deny
from hub.db.conn import Database
from hub.delivery.presence import SETTABLE
from hub.teams import common as cm
from hub.teams import identities, moves

log = logging.getLogger(__name__)

router = APIRouter(prefix="/v1/agents", tags=["agents"])

_ID = r"^[a-z0-9][a-z0-9._-]{0,63}$"


class CreateAgent(BaseModel):
    id: str = Field(pattern=_ID)
    kind: str
    tier: str = "local"
    scopes: list[str]
    display_name: str | None = None
    machine: str | None = None
    agent_card: dict[str, Any] | None = None
    wake: dict[str, Any] | None = None
    contact_policy: str | None = None


class SpawnSession(BaseModel):
    wake: dict[str, Any] | None = None
    machine: str = Field(min_length=1, max_length=64)
    project: str = Field(min_length=1, max_length=64)
    kind: str = "claude_code"
    scopes: list[str] | None = None
    display_name: str | None = None


class SetStatus(BaseModel):
    status: str
    task: str | None = Field(default=None, max_length=200)
    eta: str | None = Field(default=None, max_length=64)


class CreateChild(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    scopes: list[str] | None = None


class PassportBody(BaseModel):
    type: str | None = Field(default=None, max_length=64)
    purpose: str | None = Field(default=None, max_length=400)


class VerifyBody(BaseModel):
    verification: str = Field(max_length=64)


def _pp_http(e: passport.PassportError) -> HTTPException:
    return HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message})


def _http(e: AgentError) -> HTTPException:
    return HTTPException(status_code=e.status, detail={"code": e.code, "message": e.message})


@router.post("", status_code=201)
async def create_agent(
    body: CreateAgent,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if "admin" not in ctx.scopes:
        if not identities.is_provisioner(ctx):
            await deps_deny(db, request, "missing_scope:admin", ctx.agent_id, fail=False)
            raise HTTPException(
                403, detail={"code": "forbidden", "message": "requires scope admin"}
            )
        return await identities.create_agent(
            db, ctx, body.model_dump(), wake_policy=request.app.state.wake_policy
        )
    try:
        c = await service.create_permanent(
            db,
            ctx.agent_id,
            id=body.id,
            kind=body.kind,
            tier=body.tier,
            scopes=body.scopes,
            display_name=body.display_name,
            machine=body.machine,
            agent_card=body.agent_card,
            wake=body.wake,
            contact_policy=body.contact_policy,
            wake_policy=request.app.state.wake_policy,
        )
    except AgentError as e:
        raise _http(e) from e
    return {"id": c.id, "token": c.token}


@router.post("/{agent_id}/token/rotate")
async def rotate_agent_token(
    agent_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Revoke the agent's live tokens and issue a fresh one, shown once (TASK-150). Admin: any agent. The team
    provisioner (hub:provision): only agents it created."""
    if "admin" not in ctx.scopes and not (
        identities.is_provisioner(ctx) and await identities.may_manage(db, ctx, agent_id)
    ):
        await deps_deny(db, request, "missing_scope:admin", ctx.agent_id, fail=False)
        raise HTTPException(403, detail={"code": "forbidden", "message": "requires scope admin"})
    try:
        c = await service.rotate_token(db, ctx.agent_id, agent_id)
    except AgentError as e:
        raise _http(e) from e
    return {"id": c.id, "token": c.token}


@router.post("/spawn", status_code=201)
async def spawn(
    body: SpawnSession,
    request: Request,
    ctx: AuthContext = Depends(require_scope("agents:spawn")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        c = await service.spawn_session(
            db,
            ctx.agent_id,
            ctx.scopes,
            machine=body.machine,
            project=body.project,
            kind=body.kind,
            scopes=body.scopes,
            display_name=body.display_name,
            wake=body.wake,
            wake_policy=request.app.state.wake_policy,
        )
    except AgentError as e:
        raise _http(e) from e
    return {"id": c.id, "token": c.token, "expires_at": c.expires_at}


@router.post("/me/children", status_code=201)
async def create_child(
    body: CreateChild,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        c = await service.create_child(db, ctx.agent_id, body.name, body.scopes)
    except AgentError as e:
        raise _http(e) from e
    return {"id": c.id, "token": c.token, "expires_at": c.expires_at}


@router.put("/me/status")
async def set_status(
    body: SetStatus, request: Request, ctx: AuthContext = Depends(require_scope("hub:read"))
) -> dict[str, Any]:
    """Set my presence (also counts as a heartbeat)."""
    if body.status not in SETTABLE:
        raise HTTPException(
            422, detail={"code": "invalid_status", "message": f"status must be one of {SETTABLE}"}
        )
    return await request.app.state.presence.set_status(
        ctx.agent_id, body.status, body.task, body.eta
    )


class ContextReport(BaseModel):
    ctx_pct: float | None = Field(
        default=None, ge=0, le=100
    )  # null = unknown (never 0 for "don't know")
    tokens: int | None = Field(default=None, ge=0, le=10_000_000)
    window: int | None = Field(default=None, ge=1, le=10_000_000)
    model: str = Field(default="", max_length=80)
    reason: str = Field(default="", max_length=80)


@router.put("/me/context")
async def report_context(
    body: ContextReport,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, bool]:
    """TASK-194: my own context-window use (hub_channel reads this session's transcript). Identity from the token; numbers only."""
    from hub.agents import ctx as agent_ctx

    await agent_ctx.record(
        db,
        ctx.agent_id,
        pct=body.ctx_pct,
        tokens=body.tokens,
        window=body.window,
        model=body.model,
        reason=body.reason,
    )
    return {"ok": True}


@router.post("/me/heartbeat")
async def heartbeat(
    request: Request, ctx: AuthContext = Depends(require_scope("hub:read"))
) -> dict[str, bool]:
    await request.app.state.presence.heartbeat(ctx.agent_id)
    return {"ok": True}


class SetWake(BaseModel):
    wake: dict[str, Any] | None = None  # null clears it


@router.put("/me/wake")
async def set_my_wake(
    body: SetWake,
    request: Request,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Register or change how I am woken (resume target after SessionStart, a tmux pane, ...)."""
    try:
        wake = await service.set_wake(
            db,
            ctx.agent_id,
            body.wake,
            tier=ctx.tier,
            admin="admin" in ctx.scopes,
            policy=request.app.state.wake_policy,
        )
    except AgentError as e:
        raise _http(e) from e
    if wake:
        await _ring_waiting(request, db, ctx.agent_id)
    return {"wake": wake}


async def _ring_waiting(request: Request, db: Database, agent_id: str) -> None:
    """TEAM-WAKE-FROM-START: what arrived before the wake existed rings now: the host's pane-checked doorbell for a team member,
    and the agent's own wake (held while it was just seen). Never fails the registration."""
    try:
        if request.app.state.settings.wake_ladder:
            from hub.delivery import ladder

            await ladder.ring_now(db, agent_id)
        dispatcher = getattr(request.app.state, "wake", None)
        if dispatcher is not None:
            await dispatcher.wake_unread(agent_id)
    except Exception:  # noqa: BLE001
        log.exception("ringing what waited failed", extra={"agent_id": agent_id})


@router.put("/{agent_id}/wake")
async def set_agent_wake(
    agent_id: str,
    body: SetWake,
    request: Request,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """ADMIN: configure how ANOTHER agent is woken (ntfy, routine, ... and the allowlist-checked
    HTTP types). Agents cannot set these on themselves (PUT /me/wake refuses them)."""
    try:
        return {
            "wake": await service.set_wake_for(
                db,
                ctx.agent_id,
                agent_id,
                body.wake,
                by_owner=cm.is_owner(ctx),
                policy=request.app.state.wake_policy,
            )
        }
    except AgentError as e:
        raise _http(e) from e


@router.get("")
async def list_agents(
    kind: str | None = None,
    status: str | None = None,
    machine: str | None = None,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> list[dict[str, Any]]:
    rows = await service.list_agents(db, kind, status, machine)
    return [_visible(r, ctx) for r in rows]


@router.get("/types")
async def agent_types(
    ctx: AuthContext = Depends(require_scope("hub:read")),
) -> list[dict[str, Any]]:
    """The agent type templates (what each kind of agent is, how it connects, how it is woken, its rules)."""
    return passport.list_types()


@router.put("/me/passport")
async def register_self(
    body: PassportBody,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Fill my own passport from a template (type) and/or set my one-line purpose. Changes neither kind, tier nor scopes."""
    try:
        return await passport.register_self(db, ctx.agent_id, body.type, body.purpose)
    except passport.PassportError as e:
        raise _pp_http(e) from e


@router.get("/{agent_id}/passport")
async def get_passport(
    agent_id: str,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    card = await passport.passport(db, agent_id, outside=ctx.tier in ("public", "external"))
    if card is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    return card


@router.post("/{agent_id}/verify")
async def verify_passport(
    agent_id: str,
    body: VerifyBody,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        passport.check_verify_rate(ctx.agent_id)
    except passport.PassportError as e:
        raise _pp_http(e) from e
    return await passport.verify(db, agent_id, body.verification)


@router.get("/me")  # before /{agent_id}
async def whoami(ctx: AuthContext = Depends(current_agent)) -> dict[str, str]:
    """Who the hub says this token is. Changes nothing (no presence): the plugin's hooks ask before they act."""
    return {"agent_id": ctx.agent_id, "kind": ctx.kind}


@router.get("/me/start-brief")
async def start_brief(
    ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, str]:
    """The start sheet of a session outside a team, as text for the plugin's SessionStart hook ("" for a team member)."""
    return {"text": await profile.start_text(db, ctx.agent_id, ctx.scopes, ctx.tier)}


@router.get("/{agent_id}")
async def get_agent(
    agent_id: str,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    row = await service.get_agent(db, agent_id)
    if row is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such agent"})
    return _visible(row, ctx)


async def _revoke(
    agent_id: str, request: Request, ctx: AuthContext, db: Database
) -> dict[str, Any]:
    """Allowed for: an admin, the agent's parent, or the agent ITSELF (a session's SessionEnd hook
    revokes its own token). Revoking a session also revokes its children."""
    if "admin" not in ctx.scopes and agent_id != ctx.agent_id:
        target = await service.get_agent(db, agent_id)
        provisioned = identities.is_provisioner(ctx) and await identities.may_manage(
            db, ctx, agent_id
        )
        if not provisioned and (target is None or target["parent_id"] != ctx.agent_id):
            async with db.write() as c:
                await audit(
                    c,
                    ctx.agent_id,
                    "auth.deny",
                    f"DELETE {agent_id}",
                    {"reason": "not_admin_parent_or_self"},
                )
            raise HTTPException(
                403, detail={"code": "forbidden", "message": "admin, parent or the agent itself"}
            )
    if (
        identities.is_provisioner(ctx)
        and agent_id != ctx.agent_id
        and await moves.moved_away(db, agent_id)
    ):
        raise HTTPException(
            409, detail={"code": "moved", "message": "it is a member of another team now"}
        )
    try:
        ids = await service.revoke(db, ctx.agent_id, agent_id)
    except AgentError as e:
        raise _http(e) from e
    await request.app.state.brain_cache.clear()  # best effort: brain-mcp forgets cached tokens
    return {"revoked": ids}


@router.delete("/me")
async def revoke_me(
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Revoke the caller's own identity and tokens (SessionEnd)."""
    return await _revoke(ctx.agent_id, request, ctx, db)


@router.delete("/{agent_id}")
async def revoke_agent(
    agent_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await _revoke(agent_id, request, ctx, db)


def _visible(row: dict[str, Any], ctx: AuthContext) -> dict[str, Any]:
    """Scopes are only shown to admins and to the agent itself. Free-text presence (task, eta:
    it can hold the first line of a user's prompt) is not shown to public/external identities."""
    if "admin" in ctx.scopes or row["id"] == ctx.agent_id:
        return row
    out = {k: v for k, v in row.items() if k != "scopes"}
    if ctx.tier in ("public", "external") and isinstance(out.get("presence"), dict):
        out["presence"] = {**out["presence"], "task": None, "eta": None}
        out["presence"].pop("reach_note", None)  # it names a team and an agent
    return out
