"""REST: send and history (docs/20 section 7). Include with prefix /v1."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from hub.auth.deps import AuthContext, current_agent
from hub.limits import get_limits
from hub.messages import reactions, service
from hub.rooms.errors import HubError

router = APIRouter(tags=["messages"])
Ctx = Annotated[AuthContext, Depends(current_agent)]


class SendBody(BaseModel):
    # No `from`/`sender` field exists; unknown fields are ignored, never trusted.
    model_config = ConfigDict(extra="ignore")
    body: str
    data: dict[str, Any] | None = None
    kind: Literal["text", "status", "handoff"] = "text"
    thread_root: str | None = None
    mentions: list[str] = Field(default_factory=list)
    requires_ack: bool = False


def _kw(b: SendBody, request: Request) -> dict[str, Any]:
    return {
        "data": b.data,
        "kind": b.kind,
        "thread_root": b.thread_root,
        "mentions": b.mentions,
        "requires_ack": b.requires_ack,
        "limits": get_limits(request.app.state),
    }


@router.post("/rooms/{room}/messages", status_code=201)
async def send(request: Request, ctx: Ctx, room: str, b: SendBody):
    db = request.app.state.db
    sent = await service.send_message(db, ctx, room, b.body, **_kw(b, request))
    await service.notify_committed(request.app.state, db, sent, ctx.agent_id)
    return sent


@router.post("/dm/{agent_id}/messages", status_code=201)
async def send_dm(request: Request, ctx: Ctx, agent_id: str, b: SendBody):
    db = request.app.state.db
    sent = await service.send_dm(db, ctx, agent_id, b.body, **_kw(b, request))
    await service.notify_committed(request.app.state, db, sent, ctx.agent_id)
    return sent


class ReactBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    emoji: str = Field(min_length=1, max_length=16)


@router.post("/messages/{message_id}/reactions")
async def react(request: Request, ctx: Ctx, message_id: str, b: ReactBody):
    """TASK-142: toggle my emoji reaction on a message of a room I am in (react again = remove). Informational only."""
    db = request.app.state.db
    res = await reactions.toggle(db, ctx, message_id, b.emoji, limits=get_limits(request.app.state))
    await reactions.publish(request.app.state, db, res, ctx.kind)
    return {k: res[k] for k in ("message_id", "emoji", "added", "reactions")}


@router.get("/reactions")
async def my_reactions(
    request: Request,
    ctx: Ctx,
    since: int | None = Query(default=None, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
):
    """Reactions others added to MY messages after `since` (default: after my read cursor), oldest first. `next_since` is the
    cursor to pass next time; pass `mark=true` semantics via POST /v1/reactions/read."""
    db = request.app.state.db
    if "hub:read" not in ctx.scopes:
        raise HubError(403, "missing scope hub:read")
    cur = await reactions.cursor(db, ctx.agent_id) if since is None else since
    items = await reactions.notices(db, ctx.agent_id, cur, limit)
    return {"reactions": items, "next_since": items[-1]["id"] if items else cur}


class ReactionsRead(BaseModel):
    up_to: int = Field(ge=0)


@router.post("/reactions/read")
async def reactions_read(request: Request, ctx: Ctx, b: ReactionsRead):
    db = request.app.state.db
    if "hub:read" not in ctx.scopes:
        raise HubError(403, "missing scope hub:read")
    await reactions.advance(db, ctx.agent_id, min(b.up_to, await reactions.top_id(db)))
    return {"up_to": b.up_to}


@router.get("/rooms/{room}/messages")
async def history(
    request: Request,
    ctx: Ctx,
    room: str,
    before: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=100),
    q: str | None = Query(default=None, max_length=200),
):
    return await service.history(request.app.state.db, ctx, room, before, limit, q)
