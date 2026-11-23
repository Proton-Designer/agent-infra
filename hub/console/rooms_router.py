"""Rooms and DMs list routes (TASK-130): the New DM picker and the owner's Archive / Unarchive. Owner cookie + CSRF like the rest of
the console; PRIVATE app only. Archive here is the console's own organisation (rooms.console_state): the room keeps working and
nothing is deleted. Audited with the owner as actor."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response

from hub.auth.deps import AuthContext, get_db
from hub.console import rooms_view, service
from hub.dashboard import auth
from hub.dashboard.router import _owner_or_redirect, render

router = APIRouter(prefix="/dashboard", tags=["console"], include_in_schema=False)


@router.get("/dm", response_class=HTMLResponse)
async def dm_picker(request: Request) -> Response:
    """New DM: pick an agent by name; the existing /dm/{agent} page opens the conversation or its first-message composer."""
    got = await _owner_or_redirect(request)
    if isinstance(got, Response):
        return got
    db = get_db(request)
    bar = await service.status_bar(db, request.app.state, got.agent_id, None)
    return render(
        request,
        "console/dm_pick.html",
        agents=await rooms_view.agent_picker(db, got.agent_id),
        bar=bar,
        paused=bar["paused"],
        active="channels",
    )


async def _set(request: Request, room_id: str, ctx: AuthContext, state: str) -> Response:
    auth.check_csrf(request)
    if not await rooms_view.set_state(get_db(request), ctx.agent_id, room_id, state):
        raise HTTPException(404, detail={"code": "not_found", "message": "no such room"})
    return Response(status_code=204, headers={"HX-Redirect": "/dashboard/channels"})


@router.post("/channels/{room_id}/archive")
async def archive_room(
    room_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    return await _set(request, room_id, ctx, "archived")


@router.post("/channels/{room_id}/unarchive")
async def unarchive_room(
    room_id: str, request: Request, ctx: AuthContext = Depends(auth.owner)
) -> Response:
    return await _set(request, room_id, ctx, "visible")
