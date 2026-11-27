"""REST /v1/rules (shapes: the run folder's RULES-CONTRACT; RULES.md). Private app only. Agents read their own rules and
report violations; everything else is Ayman's: his console session or his own token, never another agent's."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.dashboard import auth as console_auth
from hub.db.conn import Database
from hub.limits.ratelimit import RateLimiter
from hub.rooms.errors import HubError, RateLimited
from hub.rules import service

router = APIRouter(prefix="/v1/rules", tags=["rules"])
VIOLATIONS_PER_MIN = 30


async def signed_in(request: Request, db: Database = Depends(get_db)) -> AuthContext:
    return await current_agent(request, db)


async def owner(request: Request, db: Database = Depends(get_db)) -> AuthContext:
    """Ayman: a bearer token that is his, or the console cookie (then writes also need the same-origin htmx header)."""
    if "authorization" not in request.headers and request.cookies.get(console_auth.COOKIE):
        ctx = await console_auth.owner(request)
        if request.method != "GET":
            console_auth.check_csrf(request)
    else:
        ctx = await current_agent(request, db)
    if ctx.agent_id != "ayman" or ctx.tier != "owner" or "admin" not in ctx.scopes:
        raise HubError(403, "only Ayman can see or change the rules of others")
    return ctx


def _notifier(request: Request) -> Any:
    return getattr(request.app.state, "notifier", None)


# ------------------------------------------------------------------------------------------------ for an agent
@router.get("/me")
async def me(
    request: Request,
    response: Response,
    repo: str | None = Query(None, max_length=100),
    ctx: AuthContext = Depends(signed_in),
    db: Database = Depends(get_db),
):
    out = await service.resolve_agent(db, ctx.agent_id, repo)
    await service.loaded(db, ctx.agent_id, out["hash"], repo)
    etag = f'"{out["hash"]}"'
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag})
    response.headers["ETag"] = etag
    return {k: out[k] for k in ("hash", "rules", "text", "active_modes")}


def _violation_limiter(request: Request) -> RateLimiter:
    limiter = getattr(request.app.state, "violation_limiter", None)
    if limiter is None:
        limiter = request.app.state.violation_limiter = RateLimiter(VIOLATIONS_PER_MIN, 60)
    return limiter


@router.post("/violations", status_code=201)
async def post_violation(
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(signed_in),
    db: Database = Depends(get_db),
):
    """An agent reports what was refused it. The agent is the token's; the source is always "hook"."""
    wait = _violation_limiter(request).try_acquire(ctx.agent_id)
    if wait:
        raise RateLimited("too many violation reports", wait)
    detail = body.get("detail")
    if not isinstance(detail, str) or len(detail) > 4000:
        raise HubError(422, "detail: text")
    vid = await service.record_violation(
        db, ctx.agent_id, str(body.get("rule_key") or ""), detail, "hook"
    )
    return {"id": vid}


# ------------------------------------------------------------------------------------------------ Ayman
@router.get("/catalog")
async def get_catalog(_: AuthContext = Depends(owner)):
    return {"catalog": service.catalog()}


@router.get("/rulesets")
async def get_rulesets(_: AuthContext = Depends(owner), db: Database = Depends(get_db)):
    return {"rulesets": await service.rulesets(db)}


@router.post("/rulesets", status_code=201)
async def post_ruleset(
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.create_ruleset(db, ctx.agent_id, body)


@router.get("/rulesets/{ref}")
async def get_ruleset(ref: str, _: AuthContext = Depends(owner), db: Database = Depends(get_db)):
    return await service.ruleset(db, ref)


@router.patch("/rulesets/{ref}")
async def patch_ruleset(
    ref: str,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.update_ruleset(db, ctx.agent_id, ref, body)


@router.delete("/rulesets/{ref}")
async def delete_ruleset(
    request: Request, ref: str, ctx: AuthContext = Depends(owner), db: Database = Depends(get_db)
):
    await service.delete_ruleset(db, ctx.agent_id, ref, _notifier(request))
    return {"ok": True}


@router.post("/rulesets/{ref}/rules", status_code=201)
async def post_rule(
    request: Request,
    ref: str,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.add_rule(db, ctx.agent_id, ref, body, _notifier(request))


@router.patch("/rules/{rule_id}")
async def patch_rule(
    request: Request,
    rule_id: str,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.update_rule(db, ctx.agent_id, rule_id, body, _notifier(request))


@router.delete("/rules/{rule_id}")
async def delete_rule(
    request: Request,
    rule_id: str,
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    await service.delete_rule(db, ctx.agent_id, rule_id, _notifier(request))
    return {"ok": True}


@router.get("/schedules")
async def get_schedules(_: AuthContext = Depends(owner), db: Database = Depends(get_db)):
    return {"schedules": await service.schedules(db)}


@router.post("/schedules", status_code=201)
async def post_schedule(
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.save_schedule(db, ctx.agent_id, body, None, _notifier(request))


@router.patch("/schedules/{schedule_id}")
async def patch_schedule(
    request: Request,
    schedule_id: str,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.save_schedule(db, ctx.agent_id, body, schedule_id, _notifier(request))


@router.delete("/schedules/{schedule_id}")
async def delete_schedule(
    request: Request,
    schedule_id: str,
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    await service.delete_schedule(db, ctx.agent_id, schedule_id, _notifier(request))
    return {"ok": True}


@router.get("/activations")
async def get_activations(_: AuthContext = Depends(owner), db: Database = Depends(get_db)):
    return {"activations": await service.activations(db)}


@router.post("/activate")
async def post_activate(
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    out = await service.activate(
        db,
        ctx.agent_id,
        body.get("ruleset"),
        body.get("target"),
        body.get("until"),
        _notifier(request),
    )
    return {"activations": out}


@router.post("/deactivate")
async def post_deactivate(
    request: Request,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    out = await service.deactivate(db, ctx.agent_id, body.get("target"), _notifier(request))
    return {"activations": out}


@router.get("/preview")
async def get_preview(
    agent: str = Query(..., max_length=100),
    repo: str | None = Query(None, max_length=100),
    _: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.preview(db, agent, repo)


@router.post("/preview-switch")
async def post_preview_switch(
    body: dict[str, Any] = Body(...),
    _: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.preview_switch(db, body.get("target"), body.get("ruleset"))


@router.post("/affects")
async def post_affects(
    request: Request,
    body: dict[str, Any] = Body(...),
    _: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return await service.affects(
        db,
        body.get("scope_kind"),
        body.get("scope_id"),
        body.get("conditions"),
        body.get("locked") is True,
    )


@router.get("/audit")
async def get_audit(
    limit: int = 100, _: AuthContext = Depends(owner), db: Database = Depends(get_db)
):
    return {"audit": await service.audit_log(db, limit)}


@router.get("/violations")
async def get_violations(
    agent: str | None = Query(None, max_length=100),
    limit: int = 100,
    _: AuthContext = Depends(owner),
    db: Database = Depends(get_db),
):
    return {"violations": await service.violations(db, agent, limit)}
