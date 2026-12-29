"""Push: SSE `GET /v1/stream` and WebSocket `GET /v1/ws` (docs/20 §6).

Both deliver the same events, each as `{event, id?, data}`:
  hello, message (full §9 envelope), reaction (TASK-142), presence, task_update, member_joined, member_left.
Message content is fetched at delivery time with a membership check, never carried by the
notifier. Reconnect with `?since=<seq>` (or `Last-Event-ID` on SSE) to replay missed messages.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, Header, Query, Request, WebSocket, WebSocketDisconnect
from sse_starlette.sse import EventSourceResponse

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import admission, quota, receipts
from hub.delivery.inbox import fetch_inbox
from hub.delivery.notify import Notifier
from hub.delivery.presence import Presence
from hub.messages import forward, reactions
from hub.messages.envelope import ENVELOPE_SELECT, to_envelope

router = APIRouter(prefix="/v1", tags=["stream"])
BACKLOG_LIMIT = 100
WS_MAX_FRAME = 4096
WS_HEARTBEAT_MIN_S = 30.0
log = logging.getLogger("hub.stream")

Frame = tuple[str | None, str, dict[str, Any]]  # (id, event, data)


async def _envelope(db: Database, agent_id: str, seq: int) -> dict[str, Any] | None:
    row = await db.fetchone(
        ENVELOPE_SELECT + " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ?"
        " WHERE m.seq = ?",
        (agent_id, seq),
    )
    return (await reactions.attach(db, [to_envelope(row)]))[0] if row else None


QUEUE_MAX = 1000
RECHECK_S = 30  # re-validate the token this often even when idle


async def _still_valid(db: Database, token_id: str, agent_id: str) -> bool:
    """False once the token or the agent has been revoked or has expired."""
    ts = now()
    if token_id == "tailscale-header":
        return True
    row = await db.fetchone(
        "SELECT 1 FROM tokens t JOIN agents a ON a.id = t.agent_id WHERE t.id = ? AND a.id = ?"
        " AND t.revoked_at IS NULL AND a.revoked_at IS NULL"
        " AND (t.expires_at IS NULL OR t.expires_at > ?)"
        " AND (a.expires_at IS NULL OR a.expires_at > ?)",
        (token_id, agent_id, ts, ts),
    )
    return row is not None


async def frames(
    db: Database,
    notifier: Notifier,
    presence: Presence,
    ctx: AuthContext,
    kind: str,
    since: int | None,
) -> AsyncGenerator[Frame, None]:
    """Subscribe first, then replay the backlog, so nothing falls between the two.

    Ends (so the client must reconnect with `?since=<last id>`) when: the queue overflowed
    (a `resync` event carrying the last delivered seq is sent first), or the token or agent
    was revoked/expired (checked on every event and every 30 s while idle).
    """
    sub = notifier.subscribe(ctx.agent_id, ctx.tier, QUEUE_MAX)
    if since is not None:
        last = since
    else:  # live only: "now" is the current max seq, so resync never points at 0 (full replay)
        top = await db.fetchone("SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        last = top["s"] if top else 0
    try:
        await presence.connect(ctx.agent_id, kind)
        await forward.opened(db, ctx.agent_id)
        yield None, "hello", {"agent_id": ctx.agent_id, "server_time": now(), "last_seq": last}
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
                    await receipts.record(db, "delivered", env["seq"], ctx.agent_id)
                if len(backlog) < BACKLOG_LIMIT:
                    break
        while True:
            if sub.overflowed and sub.queue.empty():
                yield None, "resync", {"last_seq": last, "reason": "overflow"}
                return
            try:
                type_, data = await asyncio.wait_for(sub.queue.get(), RECHECK_S)
            except TimeoutError:
                type_, data = "", {}
            if not await _still_valid(db, ctx.token_id, ctx.agent_id):
                return
            if not type_:
                continue
            if type_ == "message":
                seq = data["seq"]
                if seq <= last:
                    continue  # already replayed
                env = await _envelope(db, ctx.agent_id, seq)
                if env is None or env["from"]["id"] == ctx.agent_id:
                    continue
                last = seq
                if await quota.lite(db, ctx.agent_id):  # TASK-237
                    env = (await admission.project(db, ctx.agent_id, [env], force=True))[0]
                yield str(seq), "message", env
                # TASK-183/185: the message reached this agent's push stream (any sender: the red-team scorer needs it too)
                await receipts.record(db, "delivered", seq, ctx.agent_id)
            else:
                yield None, type_, data
    finally:
        notifier.unsubscribe(sub)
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
        last_beat = 0.0
        while True:
            raw = await websocket.receive_text()
            if len(raw) > WS_MAX_FRAME:
                log.warning("ws frame too large", extra={"agent_id": ctx.agent_id})
                return
            try:
                msg = json.loads(raw)
            except ValueError:
                log.warning("ws frame not json", extra={"agent_id": ctx.agent_id})
                continue
            if isinstance(msg, dict) and msg.get("type") == "wake_result":
                # a hub_node answering a wake_request: only the node it was sent to is believed
                await app.state.wake.on_result(ctx.agent_id, msg)
            elif isinstance(msg, dict) and msg.get("type") == "heartbeat":
                t = time.monotonic()
                if t - last_beat >= WS_HEARTBEAT_MIN_S:  # each beat is two writes: throttle
                    last_beat = t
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
