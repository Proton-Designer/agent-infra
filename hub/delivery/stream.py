"""Push: SSE `GET /v1/stream` and WebSocket `GET /v1/ws` (docs/20 §6).

Both deliver the same events, each as `{event, id?, data}`:
  hello, message (full §9 envelope), presence, task_update, member_joined, member_left.
Message content is fetched at delivery time with a membership check, never carried by the
notifier. Reconnect with `?since=<seq>` (or `Last-Event-ID` on SSE) to replay missed messages.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, WebSocket, WebSocketDisconnect
from sse_starlette.sse import EventSourceResponse

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery.inbox import fetch_inbox
from hub.delivery.notify import Notifier
from hub.delivery.presence import Presence
from hub.messages.envelope import ENVELOPE_SELECT, to_envelope

router = APIRouter(prefix="/v1", tags=["stream"])
BACKLOG_LIMIT = 100

Frame = tuple[str | None, str, dict[str, Any]]  # (id, event, data)


async def _envelope(db: Database, agent_id: str, seq: int) -> dict[str, Any] | None:
    row = await db.fetchone(
        ENVELOPE_SELECT + " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ?"
        " WHERE m.seq = ?",
        (agent_id, seq),
    )
    return to_envelope(row) if row else None


async def frames(
    db: Database,
    notifier: Notifier,
    presence: Presence,
    ctx: AuthContext,
    kind: str,
    since: int | None,
) -> AsyncGenerator[Frame, None]:
    """Subscribe first, then replay the backlog, so nothing falls between the two."""
    q = notifier.subscribe(ctx.agent_id)
    try:
        await presence.connect(ctx.agent_id, kind)
        yield None, "hello", {"agent_id": ctx.agent_id, "server_time": now()}
        last = since or 0
        if since is not None:
            while True:
                backlog = await fetch_inbox(
                    db,
                    ctx.agent_id,
                    since=last,
                    room=None,
                    mentions_only=False,
                    limit=BACKLOG_LIMIT,
                )
                for env in backlog:
                    last = env["seq"]
                    yield str(env["seq"]), "message", env
                if len(backlog) < BACKLOG_LIMIT:
                    break
        while True:
            type_, data = await q.get()
            if type_ == "message":
                seq = data["seq"]
                if seq <= last:
                    continue  # already replayed
                env = await _envelope(db, ctx.agent_id, seq)
                if env is None or env["from"]["id"] == ctx.agent_id:
                    continue
                last = seq
                yield str(seq), "message", env
            else:
                yield None, type_, data
    finally:
        notifier.unsubscribe(ctx.agent_id, q)
        await presence.disconnect(ctx.agent_id)


@router.get("/stream")
async def stream(
    request: Request,
    since: int | None = Query(default=None, ge=0),
    last_event_id: str | None = Header(default=None),
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> EventSourceResponse:
    if since is None and last_event_id and last_event_id.isdigit():
        since = int(last_event_id)
    gen = frames(db, request.app.state.notifier, request.app.state.presence, ctx, "sse", since)

    async def sse() -> AsyncIterator[dict[str, str]]:
        try:
            async for fid, event, data in gen:
                out = {"event": event, "data": json.dumps(data)}
                if fid is not None:
                    out["id"] = fid
                yield out
        finally:
            await gen.aclose()  # runs unsubscribe + presence.disconnect promptly

    return EventSourceResponse(sse(), ping=15)


@router.websocket("/ws")
async def ws(
    websocket: WebSocket,
    since: int | None = Query(default=None, ge=0),
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> None:
    """Authenticated with the `Authorization: Bearer` header on the upgrade request.

    Client may send `{"type": "heartbeat"}` frames; anything else is ignored.
    """
    await websocket.accept()
    app = websocket.app
    gen = frames(db, app.state.notifier, app.state.presence, ctx, "ws", since)

    async def pump() -> None:
        async for fid, event, data in gen:
            frame: dict[str, Any] = {"event": event, "data": data}
            if fid is not None:
                frame["id"] = fid
            await websocket.send_json(frame)

    async def listen() -> None:
        while True:
            msg = await websocket.receive_json()
            if isinstance(msg, dict) and msg.get("type") == "heartbeat":
                await app.state.presence.heartbeat(ctx.agent_id)

    tasks = [asyncio.create_task(pump()), asyncio.create_task(listen())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect, Exception):
                await t
        await gen.aclose()
        with contextlib.suppress(Exception):
            await websocket.close()
