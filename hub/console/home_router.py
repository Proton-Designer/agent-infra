"""Home briefing JSON (TASK-171): GET /dashboard/api/home, POST .../snooze and .../done. Owner session; POSTs same-origin + HX header."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from hub.auth.deps import AuthContext
from hub.console import home
from hub.dashboard import auth
from hub.rooms.errors import HubError

router = APIRouter(prefix="/dashboard/api/home", tags=["console"])
NOSTORE = {"Cache-Control": "no-store"}


async def _args(request: Request) -> dict[str, str]:
    ct = request.headers.get("content-type", "")
    try:
        data = await request.json() if "json" in ct else dict(await request.form())
    except Exception:
        data = {}
    return {k: str(v) for k, v in (data if isinstance(data, dict) else {}).items()}


def _err(e: HubError) -> JSONResponse:
    msg = e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
    return JSONResponse({"ok": False, "error": msg}, status_code=e.status_code, headers=NOSTORE)


@router.get("")
async def get_home(request: Request, hidden: int = 0, ctx: AuthContext = Depends(auth.owner)):
    data = await home.build(
        request.app.state.db, request.app.state, ctx, include_hidden=bool(hidden)
    )
    return JSONResponse(data, headers=NOSTORE)


@router.post("/snooze")
async def post_snooze(request: Request, ctx: AuthContext = Depends(auth.owner)):
    auth.check_csrf(request)
    a = await _args(request)
    try:
        until = await home.snooze(
            request.app.state.db,
            ctx,
            a.get("key", ""),
            a.get("until", ""),
            app_state=request.app.state,
        )
    except HubError as e:
        return _err(e)
    return JSONResponse({"ok": True, "until": until}, headers=NOSTORE)


@router.post("/done")
async def post_done(request: Request, ctx: AuthContext = Depends(auth.owner)):
    auth.check_csrf(request)
    try:
        await home.done(request.app.state.db, ctx, (await _args(request)).get("key", ""))
    except HubError as e:
        return _err(e)
    return JSONResponse({"ok": True}, headers=NOSTORE)
