"""Home briefing JSON (TASK-171): GET /dashboard/api/home, POST .../snooze and .../done. Owner session; POSTs same-origin + HX header.
Each item the GET returns carries `stamp`; snooze and done take it back as `seen` and answer 409 when the item has changed."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from hub.auth.deps import AuthContext
from hub.console import home, needs_card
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
    card = data["needs"]["card"]
    stamps = {
        r["key"]: needs_card.stamp(request.cookies.get(auth.COOKIE, ""), r["seen"])
        for r in [*card["bound"], *card["rows"]]
    }
    for it in [*data["needs"]["items"], *card["rows"], *card["notices"]]:
        it["stamp"] = stamps[it["key"]]
    return JSONResponse(data, headers=NOSTORE)


async def _shown(request: Request, ctx: AuthContext, a: dict[str, str]) -> dict[str, Any]:
    """The item as it is now, if `seen` is the stamp the GET gave for exactly that; else 409."""
    return await needs_card.shown_item(
        request.app.state.db, request.app.state, ctx.agent_id, a.get("key", ""),
        request.cookies.get(auth.COOKIE, ""), a.get("seen", "")[:64], datetime.now(UTC),
    )  # fmt: skip


@router.post("/snooze")
async def post_snooze(request: Request, ctx: AuthContext = Depends(auth.owner)):
    auth.check_csrf(request)
    a = await _args(request)
    try:
        await _shown(request, ctx, a)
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
    a = await _args(request)
    try:
        shown = await _shown(request, ctx, a)
        await home.done(request.app.state.db, ctx, a.get("key", ""), shown=shown)
    except HubError as e:
        return _err(e)
    return JSONResponse({"ok": True}, headers=NOSTORE)
