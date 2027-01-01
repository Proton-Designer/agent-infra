"""REST: send and history (docs/20 section 7). Include with prefix /v1."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from hub.agents.alias import resolve as alias_resolve
from hub.auth.deps import AuthContext, current_agent
from hub.delivery import queue
from hub.limits import get_limits
from hub.messages import attachments, reactions, roles, service
from hub.rooms import service as rooms
from hub.rooms.errors import HubError

router = APIRouter(tags=["messages"])
Ctx = Annotated[AuthContext, Depends(current_agent)]


def _role_admin(request: Request, ctx: AuthContext) -> None:
    if not roles.ON:
        raise HubError(404, "roles are off on this hub")
    roles._owner_only(ctx)


@router.get("/roles")
async def list_role_holders(request: Request, ctx: Ctx):
    _role_admin(request, ctx)
    return {"roles": await roles.listing(request.app.state.db)}


@router.put("/roles/{role}/holders/{agent_id}")
async def grant_role(request: Request, ctx: Ctx, role: str, agent_id: str):
    """TASK-242: Ayman only: the token says who is asking."""
    _role_admin(request, ctx)
    await roles.grant(request.app.state.db, ctx, role, agent_id)
    return {"role": f"{role}@", "agent": agent_id}


@router.delete("/roles/{role}/holders/{agent_id}")
async def remove_role(request: Request, ctx: Ctx, role: str, agent_id: str):
    _role_admin(request, ctx)
    await roles.remove(request.app.state.db, ctx, role, agent_id)
    return {"role": f"{role}@", "removed": agent_id}


class SendBody(BaseModel):
    # No `from`/`sender` field exists; unknown fields are ignored, never trusted.
    model_config = ConfigDict(extra="ignore")
    body: str
    data: dict[str, Any] | None = None
    kind: Literal["text", "status", "handoff"] = "text"
    thread_root: str | None = None
    mentions: list[str] = Field(default_factory=list)  # "everyone" = the whole room (lead/owner)
    cc: list[str] = Field(default_factory=list)  # for their information: never rung
    requires_ack: bool = False
    now: bool = False  # ring at once: only when the recipient must act within minutes (4 per hour)
    attachments: list[str] = Field(
        default_factory=list, max_length=5
    )  # ids from an upload (TASK-165)
    client_msg_id: str | None = Field(
        default=None, min_length=1, max_length=64
    )  # TASK-228: makes a retry safe


def _kw(b: SendBody, request: Request) -> dict[str, Any]:
    return {
        "data": b.data,
        "kind": b.kind,
        "thread_root": b.thread_root,
        "mentions": b.mentions,
        "cc": b.cc,
        "requires_ack": b.requires_ack,
        "ring_now": b.now,
        "attachments": b.attachments,
        "client_msg_id": b.client_msg_id,
        "limits": get_limits(request.app.state),
    }


async def _with_delivery(request: Request, ctx, sent: dict, b) -> dict:
    db = request.app.state.db
    named = [*(getattr(b, "mentions", None) or []), *sent.get("mentioned_from_text", [])]
    got = await queue.for_send(db, ctx.tier, sent, ctx.agent_id, named or None)
    left_out = await attachments.who_cannot_open(db, request.app.state, sent, ctx.agent_id)
    sent = {k: v for k, v in sent.items() if not k.startswith("_")}
    if left_out:
        sent["cannot_open"] = left_out
    return {**sent, "delivery": got} if got else sent


@router.post("/rooms/{room}/messages", status_code=201)
async def send(request: Request, ctx: Ctx, room: str, b: SendBody):
    db = request.app.state.db
    sent = await service.send_message(db, ctx, room, b.body, **_kw(b, request))
    await service.notify_committed(request.app.state, db, sent, ctx.agent_id)
    return await _with_delivery(request, ctx, sent, b)


@router.post("/dm/{agent_id}/messages", status_code=201)
async def send_dm(request: Request, ctx: Ctx, agent_id: str, b: SendBody):
    db = request.app.state.db
    if roles.is_address(agent_id):  # TASK-242
        kw = _kw(b, request)
        kw.pop("limits")
        if kw.pop("cc"):  # ROOM-ADDRESSING: a role address is a DM to one holder
            raise HubError(422, "cc goes with a room: a DM already reaches its one reader")
        kw.pop("ring_now")  # a role goes to a holder who is there
        return await roles.send(db, request.app.state, ctx, agent_id, b.body, **kw)
    sent = await service.send_dm(db, ctx, agent_id, b.body, **_kw(b, request))
    await service.notify_committed(request.app.state, db, sent, ctx.agent_id)
    return await _with_delivery(request, ctx, sent, b)


@router.get("/messages/{message_id}/status")
async def message_status(request: Request, ctx: Ctx, message_id: str):
    """TASK-213: where my own message is now (queued with an estimate, delivered, read, working, replied, offline, paused)."""
    if "hub:read" not in ctx.scopes:
        raise HubError(403, "hub:read required")
    return await queue.message_status(request.app.state.db, ctx.agent_id, ctx.tier, message_id)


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
    thread: str | None = Query(default=None, max_length=64),
    task: str | None = Query(default=None, max_length=64),
):
    return await service.history(request.app.state.db, ctx, room, before, limit, q, thread, task)


async def _upload(request: Request, ctx: AuthContext, room: dict) -> dict[str, Any]:
    form = await request.form(max_files=1, max_fields=4)
    up = form.get("file")
    if up is None or isinstance(up, str):
        raise HubError(422, "multipart field `file` is required")
    return await attachments.save_upload(
        request.app.state.db, request.app.state.settings, ctx, room, up
    )


@router.post("/rooms/{room}/attachments", status_code=201)
async def upload_to_room(request: Request, ctx: Ctx, room: str):
    """multipart/form-data, field `file` (one per request, <= 25 MB). Authorised like a send BEFORE the body is parsed; the returned id goes
    in `attachments` of the message that follows (TASK-165)."""
    db = request.app.state.db
    r = await attachments.authorize_upload(db, ctx, room, get_limits(request.app.state))
    attachments.check_length(request.headers.get("content-length"))
    return await _upload(request, ctx, r)


@router.post("/dm/{agent_id}/attachments", status_code=201)
async def upload_to_dm(request: Request, ctx: Ctx, agent_id: str):
    db = request.app.state.db
    limits = get_limits(request.app.state)
    attachments.check_length(request.headers.get("content-length"))
    room = await rooms.ensure_dm(db, ctx, await alias_resolve(db, agent_id), limits)
    await attachments.authorize_upload(db, ctx, room["id"], limits)
    return await _upload(request, ctx, room)


@router.get("/attachments/{attachment_id}")
async def download(
    request: Request, ctx: Ctx, attachment_id: str, download: bool = False, preview: bool = False
):
    r, path = await attachments.open_for(
        request.app.state.db, request.app.state.settings, ctx, attachment_id
    )
    f, media, hdrs = attachments.serve(r, path, download, preview)
    return FileResponse(f, media_type=media, headers=hdrs)
