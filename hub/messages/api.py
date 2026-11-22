# pyright: reportInvalidTypeForm=false
# TODO(TASK-003): drop the line above once hub.auth.deps exists
"""REST: send and history (docs/20 section 7). Include with prefix /v1."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from hub.auth.deps import AuthContext, current_agent  # pyright: ignore[reportMissingImports]
from hub.limits import get_limits
from hub.messages import service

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
