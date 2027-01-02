"""CHAT-PERSONAS admin API (the owner's token): register, list, rename and revoke. 404 while HUB_CHAT_KEYS is off."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from hub.agents import personas, personas_requests, service
from hub.agents.label import owner_label
from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database

router = APIRouter(prefix="/v1/personas", tags=["personas"])


class NewPersona(BaseModel):
    name: str = Field(max_length=40)
    door: str = Field(max_length=64)
    purpose: str | None = Field(default=None, max_length=400)


class Answer(BaseModel):
    answer: str = Field(max_length=8)  # yes (for now) | keep | no


class Rename(BaseModel):
    display_name: str = Field(max_length=60)


def _on() -> None:
    if not personas.ON:
        raise HTTPException(404, detail={"code": "not_found", "message": "HUB_CHAT_KEYS is off"})


def _http(e: personas.PersonaError | service.AgentError) -> HTTPException:
    return HTTPException(e.status, detail={"code": e.code, "message": e.message})


@router.post("", status_code=201, dependencies=[Depends(_on)])
async def create(
    body: NewPersona,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        return await personas.create(db, ctx.agent_id, body.name, body.door, body.purpose)
    except personas.PersonaError as e:
        raise _http(e) from e


@router.get("", dependencies=[Depends(_on)])
async def listing(
    ctx: AuthContext = Depends(require_scope("admin")), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"personas": await personas.listing(db)}


@router.get("/requests", dependencies=[Depends(_on)])
async def requests(
    ctx: AuthContext = Depends(require_scope("admin")), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"requests": await personas_requests.waiting(db)}


@router.post("/requests/{request_id}", dependencies=[Depends(_on)])
async def answer(
    request_id: str,
    body: Answer,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        return await personas_requests.decide(db, ctx.agent_id, request_id, body.answer)
    except (personas.PersonaError, service.AgentError) as e:
        raise _http(e) from e


@router.patch("/{agent_id}", dependencies=[Depends(_on)])
async def rename(
    agent_id: str,
    body: Rename,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        shown = await personas.rename(db, ctx.agent_id, agent_id, body.display_name)
    except personas.PersonaError as e:
        raise _http(e) from e
    return {"id": agent_id, "label": owner_label(agent_id, shown)}


@router.delete("/{agent_id}", dependencies=[Depends(_on)])
async def revoke(
    agent_id: str,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        await personas.revoke(db, ctx.agent_id, agent_id)
    except (personas.PersonaError, service.AgentError) as e:
        raise _http(e) from e
    return {"id": agent_id, "revoked": True}
