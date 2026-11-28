"""CHAT-KEYS admin API (the owner's token): make, list, rename and revoke keys. 404 while HUB_CHAT_KEYS is off."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from hub.agents import chat_keys, service
from hub.agents.label import owner_label
from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database

router = APIRouter(prefix="/v1/chat-keys", tags=["chat-keys"])


class NewKey(BaseModel):
    name: str = Field(max_length=40)
    door: str = Field(max_length=64)
    purpose: str | None = Field(default=None, max_length=400)


class Rename(BaseModel):
    display_name: str = Field(max_length=60)


def _on() -> None:
    if not chat_keys.ON:
        raise HTTPException(404, detail={"code": "not_found", "message": "HUB_CHAT_KEYS is off"})


def _http(e: chat_keys.ChatKeyError | service.AgentError) -> HTTPException:
    return HTTPException(e.status, detail={"code": e.code, "message": e.message})


@router.post("", status_code=201, dependencies=[Depends(_on)])
async def create(
    body: NewKey,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        return await chat_keys.create(db, ctx.agent_id, body.name, body.door, body.purpose)
    except chat_keys.ChatKeyError as e:
        raise _http(e) from e


@router.get("", dependencies=[Depends(_on)])
async def listing(
    ctx: AuthContext = Depends(require_scope("admin")), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"keys": await chat_keys.listing(db)}


@router.patch("/{agent_id}", dependencies=[Depends(_on)])
async def rename(
    agent_id: str,
    body: Rename,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        shown = await chat_keys.rename(db, ctx.agent_id, agent_id, body.display_name)
    except chat_keys.ChatKeyError as e:
        raise _http(e) from e
    return {"id": agent_id, "label": owner_label(agent_id, shown)}


@router.delete("/{agent_id}", dependencies=[Depends(_on)])
async def revoke(
    agent_id: str,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        await chat_keys.revoke(db, ctx.agent_id, agent_id)
    except (chat_keys.ChatKeyError, service.AgentError) as e:
        raise _http(e) from e
    return {"id": agent_id, "revoked": True}
