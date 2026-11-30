"""Brain page data routes (TASK-131): the graph (JSON + SSE deltas) and the librarian chat panel. Owner cookie auth + CSRF exactly as
the rest of the console; PRIVATE app only. Pointers only: see hub/console/brain_graph.py."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sse_starlette.sse import EventSourceResponse

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db
from hub.auth.limiter import client_ip
from hub.console import brain, channels, service
from hub.console.brain_graph import feed_of
from hub.console.compress import Compressed
from hub.dashboard import auth
from hub.dashboard.router import SECURITY_HEADERS, render
from hub.db.util import now
from hub.delivery.stream import RECHECK_S, _still_valid
from hub.limits import get_limits
from hub.messages import service as messages
from hub.rooms.errors import HubError
from hub.rooms.service import dm_room_id

router = APIRouter(
    prefix="/dashboard/brain", tags=["console"], include_in_schema=False, route_class=Compressed
)
LIBRARIAN = "librarian"
NOSTORE = {"Cache-Control": "no-store"}


@router.get("/graph.json")
async def graph_json(request: Request, ctx: AuthContext = Depends(auth.owner)) -> JSONResponse:
    """The cached snapshot of the graph (about 30 s old at most; the SSE stream keeps open pages current)."""
    view = await feed_of(request.app.state).snapshot()
    async with get_db(request).write() as c:
        await audit(
            c,
            ctx.agent_id,
            "console.brain_graph",
            None,
            {"ok": view["ok"], "ip": client_ip(request)},
        )
    return JSONResponse(
        {**view, "reason_text": brain.REASONS.get(view["reason"] or "", "")}, headers=NOSTORE
    )


@router.get("/graph/stream")
async def graph_stream(
    request: Request, ctx: AuthContext = Depends(auth.owner)
) -> EventSourceResponse:
    """Deltas as the indexer changes the graph: {nodes_added, nodes_changed, nodes_removed, edges_added, edges_removed, counts}."""
    db = get_db(request)
    feed = feed_of(request.app.state)
    q = feed.subscribe()
    if q is None:
        raise HTTPException(429, detail={"code": "busy", "message": "too many open graph pages"})

    async def events() -> AsyncIterator[dict[str, str]]:
        try:
            yield {
                "event": "hello",
                "data": json.dumps({"server_time": now(), "version": feed.version}),
            }
            while True:
                try:
                    msg = await asyncio.wait_for(q.get(), RECHECK_S)
                except TimeoutError:
                    msg = None
                if not await _still_valid(db, ctx.token_id, ctx.agent_id):
                    return  # the cookie token was revoked since the stream opened
                if msg is not None:
                    yield {"event": msg.get("event", "delta"), "data": json.dumps(msg)}
        finally:
            feed.unsubscribe(q)

    return EventSourceResponse(events(), ping=15, headers=SECURITY_HEADERS)


# ---------------------------------------------------------------- the librarian panel
async def _status(db: Any) -> dict[str, str] | None:
    row = await db.fetchone(
        "SELECT COALESCE(p.status,'offline') AS status, p.heartbeat_at AS seen FROM agents a"
        " LEFT JOIN presence p ON p.agent_id=a.id WHERE a.id=? AND a.revoked_at IS NULL",
        (LIBRARIAN,),
    )
    if row is None:
        return None
    return {"status": row["status"], "seen": service.ago(row["seen"]) if row["seen"] else "never"}


@router.get("/librarian", response_class=HTMLResponse)
async def librarian_panel(request: Request, ctx: AuthContext = Depends(auth.owner)) -> Response:
    """The chat with the librarian: the dm:ayman:librarian feed (live through /dashboard/stream) and a composer."""
    db = get_db(request)
    room_id = dm_room_id(ctx.agent_id, LIBRARIAN)
    room = await channels.room_detail(db, room_id, ctx.agent_id)
    return render(
        request,
        "console/_brain_librarian.html",
        room=room,
        room_id=room_id,
        status=await _status(db),
    )


@router.get("/librarian/status", response_class=HTMLResponse)
async def librarian_status(request: Request, ctx: AuthContext = Depends(auth.owner)) -> Response:
    return render(
        request, "console/_brain_librarian_status.html", status=await _status(get_db(request))
    )


@router.post("/librarian/post")
async def librarian_post(
    request: Request,
    body: str = Form(default="", max_length=16000),
    attachments: list[str] = Form(default=[], max_length=5),
    ctx: AuthContext = Depends(auth.owner),
) -> JSONResponse:
    """Message the librarian as ayman through the normal send_dm: contact policy, size, hop limit and audit apply."""
    auth.check_csrf(request)
    db = get_db(request)
    if not body.strip() and not attachments:
        return JSONResponse({"ok": False, "text": "type a message first"}, headers=NOSTORE)
    try:
        sent = await messages.send_dm(
            db, ctx, LIBRARIAN, body, attachments=attachments, limits=get_limits(request.app.state)
        )
        await messages.notify_committed(request.app.state, db, sent, ctx.agent_id)
        async with db.write() as c:
            await audit(
                c,
                ctx.agent_id,
                "console.dm",
                LIBRARIAN,
                {"message": sent["id"], "ip": client_ip(request), "via": "brain"},
            )
    except HubError as e:
        detail = (
            e.detail if isinstance(e.detail, str) else (e.detail or {}).get("message", "refused")
        )
        return JSONResponse(
            {"ok": False, "text": f"not sent: {str(detail)[:120]} ({e.status_code})"},
            headers=NOSTORE,
        )
    return JSONResponse({"ok": True, "text": "sent", "room": sent["room_id"]}, headers=NOSTORE)
