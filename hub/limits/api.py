# pyright: reportInvalidTypeForm=false
# TODO(TASK-003): drop the line above once hub.auth.deps exists on main
"""Kill switch: POST /v1/admin/pause, /v1/admin/resume, GET /v1/admin/state. Owner only."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from hub.auth.deps import AuthContext, current_agent  # pyright: ignore[reportMissingImports]
from hub.db.audit import audit
from hub.limits import Limits, get_limits
from hub.rooms.errors import HubError

router = APIRouter(prefix="/admin", tags=["admin"])
Ctx = Annotated[AuthContext, Depends(current_agent)]


async def _owner_only(request: Request, ctx: AuthContext, action: str) -> None:
    if ctx.tier != "owner" or "admin" not in ctx.scopes:
        db = request.app.state.db
        async with db.write() as c:
            await audit(c, ctx.agent_id, action, None, {"reason": "owner only"}, ok=False)
        raise HubError(403, "only ayman can use admin controls")


@router.post("/pause")
async def pause(request: Request, ctx: Ctx):
    await _owner_only(request, ctx, "admin.pause")
    await Limits.set_paused(request.app.state.db, ctx.agent_id, True)
    return {"paused": True}


@router.post("/resume")
async def resume(request: Request, ctx: Ctx):
    await _owner_only(request, ctx, "admin.resume")
    await Limits.set_paused(request.app.state.db, ctx.agent_id, False)
    return {"paused": False}


@router.get("/state")
async def state(request: Request, ctx: Ctx):
    await _owner_only(request, ctx, "admin.state")
    get_limits(request.app.state)
    return {"paused": await Limits.is_paused(request.app.state.db)}
