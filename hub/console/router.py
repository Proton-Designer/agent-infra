"""Control Center pages (docs/70-control-center.md). Owner cookie auth and CSRF exactly as the dashboard's;
mounted on the PRIVATE app only (hub/app.py), never on the public one."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import channels, service
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.limits import get_limits
from hub.messages import service as messages
from hub.rooms.errors import HubError

router = APIRouter(prefix="/dashboard", tags=["console"], include_in_schema=False)


async def _chrome(
    request: Request, ctx: AuthContext, active: str = "overview", needs: list | None = None
) -> dict:
    bar = await service.status_bar(get_db(request), request.app.state, ctx.agent_id, needs)
    return {"bar": bar, "paused": bar["paused"], "active": active}


@router.get("", response_class=HTMLResponse)
async def overview_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "overview", {"ip": client_ip(request)})
    view = await service.overview(db, request.app.state, got)
    return render(
        request,
        "console/overview.html",
        view=view,
        **await _chrome(request, got, "overview", view["needs"]),
    )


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


# ---------------------------------------------------------------- Channels (CC-5)
async def _bridge_statuses(request: Request) -> dict:
    st = request.app.state
    return {
        "slack": await service._status_of(getattr(st, "slack_bridge", None)),
        "email": await service._status_of(getattr(st, "email_bridge", None)),
    }


@router.get("/channels", response_class=HTMLResponse)
async def channels_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "channels", {"ip": client_ip(request)})
    panels = channels.bridge_panels(request.app.state, await _bridge_statuses(request))
    return render(
        request,
        "console/channels.html",
        rooms=await channels.rooms_list(db, got.agent_id),
        panels=panels,
        **await _chrome(request, got, "channels"),
    )


@router.get("/fragments/bridges", response_class=HTMLResponse)
async def bridges_fragment(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    panels = channels.bridge_panels(request.app.state, await _bridge_statuses(request))
    return render(request, "console/_bridges.html", panels=panels)


@router.get("/channels/{room_id}", response_class=HTMLResponse)
async def room_page(room_id: str, request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    room = await channels.room_detail(db, room_id)
    if room is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    async with (
        db.write() as c
    ):  # the owner can read every room, DMs between agents included: audited
        await audit(
            c, got.agent_id, "dashboard.view", f"room:{room_id}", {"ip": client_ip(request)}
        )
    return render(
        request,
        "console/room.html",
        room=room,
        result=None,
        **await _chrome(request, got, "channels"),
    )


@router.post("/channels/{room_id}/post", response_class=HTMLResponse)
async def post_as_owner(
    room_id: str,
    request: Request,
    body: str = Form(max_length=16000),
    ctx: AuthContext = Depends(auth.owner),
) -> HTMLResponse:
    """Post as ayman through the normal message service: scope, room permission, pause, rate limit, hop and audit all apply."""
    auth.check_csrf(request)
    db = get_db(request)
    room = await channels.room_detail(db, room_id)
    if room is None:
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    result: dict | None
    try:
        sent = await messages.send_message(
            db, ctx, room_id, body, limits=get_limits(request.app.state)
        )
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        result = {"ok": True, "text": "sent"}
    except HubError as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        result = {"ok": False, "text": f"not sent: {detail} ({e.status_code})"}
    return render(request, "console/_post.html", room=room, result=result)
