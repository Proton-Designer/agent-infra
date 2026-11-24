"""Console endpoints for message attachments (TASK-165): upload and download as the owner session. Same rules as /v1: the
owner may post in the room (or DM the agent), Content-Length is checked before the body is parsed, CSRF as the other console POSTs."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse

from hub.agents.alias import resolve as alias_resolve
from hub.auth.deps import AuthContext, get_db
from hub.dashboard import auth
from hub.limits import get_limits
from hub.messages import attachments
from hub.rooms import service as rooms
from hub.rooms.errors import HubError

router = APIRouter(prefix="/dashboard", tags=["console"])


def _err(e: HubError) -> JSONResponse:
    msg = e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
    return JSONResponse({"ok": False, "error": msg}, status_code=e.status_code)


@router.post("/attachments")
async def upload(
    request: Request,
    room: str | None = Query(default=None, max_length=80),
    to: str | None = Query(default=None, max_length=64),
    ctx: AuthContext = Depends(auth.owner),
):
    auth.check_csrf(request)
    if (room is None) == (to is None):
        raise HTTPException(
            422, detail={"code": "bad_request", "message": "give exactly one of room or to"}
        )
    db, limits = get_db(request), get_limits(request.app.state)
    try:
        if room is not None:
            r = await attachments.authorize_upload(db, ctx, room, limits)
        else:
            assert to is not None
            dm = await rooms.ensure_dm(db, ctx, await alias_resolve(db, to), limits)
            r = await attachments.authorize_upload(db, ctx, dm["id"], limits)
        attachments.check_length(request.headers.get("content-length"))
        form = await request.form(max_files=1, max_fields=4)
        up = form.get("file")
        if up is None or isinstance(up, str):
            raise HubError(422, "multipart field `file` is required")
        return JSONResponse(
            await attachments.save_upload(db, request.app.state.settings, ctx, r, up),
            status_code=201,
        )
    except HubError as e:
        return _err(e)


@router.get("/attachments/{attachment_id}")
async def download(
    request: Request,
    attachment_id: str,
    download: bool = False,
    ctx: AuthContext = Depends(auth.owner),
):
    try:
        r, path = await attachments.open_for(
            get_db(request), request.app.state.settings, ctx, attachment_id
        )
    except HubError as e:
        return _err(e)
    return FileResponse(
        path,
        media_type=r["mime"] if r["is_image"] else "application/octet-stream",
        headers=attachments.headers(r, download),
    )
