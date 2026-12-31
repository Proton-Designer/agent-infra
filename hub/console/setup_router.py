"""Setup page (TASK-057). Owner cookie; read-only (no state-changing route); PRIVATE app only."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import home, service, setup
from hub.console.compress import Compressed
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render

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
    )


@router.get("/fragments/setup", response_class=HTMLResponse)
async def setup_fragment(request: Request, ctx: AuthContext = Depends(auth.owner)) -> HTMLResponse:
    return render(
        request,
        "console/_setup.html",
        view=await setup.setup_view(get_db(request), request.app.state, wait=setup.PAGE_WAIT_S),
    )
