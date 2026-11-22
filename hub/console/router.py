"""Control Center pages (docs/70-control-center.md). Owner cookie auth and CSRF exactly as the dashboard's;
mounted on the PRIVATE app only (hub/app.py), never on the public one."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import service
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render

router = APIRouter(prefix="/dashboard", tags=["console"], include_in_schema=False)


async def _chrome(request: Request, ctx: AuthContext) -> dict:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id)
    return {"bar": bar, "paused": bar["paused"], "active": "overview"}


@router.get("", response_class=HTMLResponse)
async def overview_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "overview", {"ip": client_ip(request)})
    view = await service.overview(db, request.app.state, got)
    return render(request, "console/overview.html", view=view, **await _chrome(request, got))


@router.get("/fragments/statusbar", response_class=HTMLResponse)
async def statusbar_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    return render(request, "console/_statusbar.html", **await _chrome(request, ctx))


@router.get("/fragments/needs", response_class=HTMLResponse)
async def needs_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    items = await service.needs_you(get_db(request), request.app.state, ctx.agent_id)
    return render(request, "console/_needs.html", needs=items)


@router.get("/fragments/online", response_class=HTMLResponse)
async def online_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request, "console/_online.html", online=await service.online_agents(get_db(request))
    )


@router.post("/ack", response_class=HTMLResponse)
async def ack(
    request: Request,
    kind: str = Form(max_length=40),
    ref: str = Form(max_length=200),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """'I have seen this' for an #ops alert (owner only, idempotent, audited)."""
    auth.check_csrf(request)
    db = get_db(request)
    await service.ack(db, ctx, kind, ref)
    async with db.write() as c:
        await audit(c, ctx.agent_id, "console.ack", ref, {"kind": kind})
    items = await service.needs_you(db, request.app.state, ctx.agent_id)
    return render(request, "console/_needs.html", needs=items)
