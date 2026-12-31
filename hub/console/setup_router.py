"""Setup page (TASK-057). Owner cookie; its one state-changing route is the blocker pass switch (NIGHT-4); PRIVATE app only."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import blocker_pass, home, service, setup
from hub.console.compress import Compressed
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render
from hub.messages import attention

router = APIRouter(
    prefix="/dashboard", tags=["console"], include_in_schema=False, route_class=Compressed
)


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request) -> Response:
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    async with db.write() as c:
        await audit(c, got.agent_id, "dashboard.view", "setup", {"ip": client_ip(request)})
    bar = await service.status_bar(db, request.app.state, got.agent_id)
    return render(
        request,
        "console/setup.html",
        view=await setup.setup_view(db, request.app.state, wait=setup.PAGE_WAIT_S),
        bar=bar,
        paused=bar["paused"],
        kept=await home.hidden_events(db, request.app.state, got.agent_id),
        active="setup",
        blockers=await _blockers(request),
        alerts=await _alerts(request),
    )


async def _alerts(request: Request) -> dict[str, object]:
    db = get_db(request)
    return {
        "mode": await attention.level_mode(db),
        "rows": await attention.recent(db),
        "levels": attention.LEVEL_WORDS,
    }


@router.post("/setup/alerts", response_class=HTMLResponse)
async def alert_mode(
    request: Request, mode: str = Form(max_length=10), ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    if mode in attention.MODES:
        await attention.set_level_mode(get_db(request), mode, ctx.agent_id, datetime.now(UTC))
    return render(request, "console/_alert_levels.html", alerts=await _alerts(request))


async def _blockers(request: Request) -> dict[str, object]:
    db = get_db(request)
    return {"mode": await blocker_pass.mode(db), "rows": await blocker_pass.listed(db)}


@router.post("/setup/blockers", response_class=HTMLResponse)
async def blocker_mode(
    request: Request, mode: str = Form(max_length=10), ctx: AuthContext = Depends(auth.owner)
) -> HTMLResponse:
    auth.check_csrf(request)
    await blocker_pass.set_mode(get_db(request), ctx, mode, datetime.now(UTC))
    return render(request, "console/_blocker_mode.html", blockers=await _blockers(request))


@router.get("/fragments/setup", response_class=HTMLResponse)
async def setup_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request,
        "console/_setup.html",
        view=await setup.setup_view(get_db(request), request.app.state, wait=setup.PAGE_WAIT_S),
    )
