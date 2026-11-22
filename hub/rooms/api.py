"""REST: rooms and membership (docs/20 section 7). Include with prefix /v1."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, current_agent
from hub.limits import get_limits
from hub.rooms import service

router = APIRouter(tags=["rooms"])
Ctx = Annotated[AuthContext, Depends(current_agent)]


class CreateRoom(BaseModel):
    name: str | None = Field(default=None, max_length=64)
    kind: Literal["group", "channel"] = "group"
    topic: str | None = Field(default=None, max_length=500)
    members: list[str] = Field(default_factory=list, max_length=50)


class Invite(BaseModel):
    agent_ids: list[str] = Field(min_length=1, max_length=50)


@router.get("/rooms")
async def list_rooms(request: Request, ctx: Ctx):
    return {"rooms": await service.list_rooms(request.app.state.db, ctx)}


@router.post("/rooms", status_code=201)
async def create_room(request: Request, ctx: Ctx, body: CreateRoom):
    return await service.create_room(
        request.app.state.db,
        ctx,
        body.name,
        body.kind,
        body.topic,
        body.members,
        get_limits(request.app.state),
    )


@router.post("/rooms/{room}/members")
async def invite(request: Request, ctx: Ctx, room: str, body: Invite):
    return {
        "invited": await service.invite(
            request.app.state.db, ctx, room, body.agent_ids, get_limits(request.app.state)
        )
    }


@router.delete("/rooms/{room}/members/{agent_id}", status_code=204)
async def remove(request: Request, ctx: Ctx, room: str, agent_id: str):
    await service.remove(request.app.state.db, ctx, room, agent_id)


@router.post("/rooms/{room}/leave", status_code=204)
async def leave(request: Request, ctx: Ctx, room: str):
    await service.leave(request.app.state.db, ctx, room)
