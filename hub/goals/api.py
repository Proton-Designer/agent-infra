"""REST for goals (docs/70-control-center.md section 5). Private app only."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.goals import service

router = APIRouter(prefix="/v1/goals", tags=["goals"])


class GoalBody(BaseModel):
    title: str = Field(min_length=1, max_length=service.MAX_TITLE)
    why: str | None = Field(default=None, max_length=service.MAX_WHY)
    owner_id: str | None = None
    target_date: str | None = None
    brain_refs: list[str] | None = Field(default=None, max_length=service.MAX_REFS)


class GoalPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=service.MAX_TITLE)
    why: str | None = Field(default=None, max_length=service.MAX_WHY)
    status: str | None = None
    owner_id: str | None = None
    target_date: str | None = None
    brain_refs: list[str] | None = Field(default=None, max_length=service.MAX_REFS)


@router.post("", status_code=201)
async def create(
    body: GoalBody,
    ctx: AuthContext = Depends(require_scope("hub:goals")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.create_goal(
        db, ctx, body.title, why=body.why, owner_id=body.owner_id,
        target_date=body.target_date, brain_refs=body.brain_refs,
    )  # fmt: skip


@router.get("")
async def list_(
    status: str | None = Query(default=None),
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return {"goals": await service.list_goals(db, ctx, status)}


@router.get("/{goal_id}")
async def get(
    goal_id: str,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.get_goal(db, ctx, goal_id)


@router.patch("/{goal_id}")
async def patch(
    goal_id: str,
    body: GoalPatch,
    ctx: AuthContext = Depends(require_scope("hub:goals")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    fields = body.model_dump(exclude_unset=True)
    return await service.update_goal(db, ctx, goal_id, **fields)


@router.put("/{goal_id}/tasks/{message_id}")
async def link(
    goal_id: str,
    message_id: str,
    ctx: AuthContext = Depends(require_scope("hub:goals")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.link_task(db, ctx, message_id, goal_id)


@router.delete("/{goal_id}/tasks/{message_id}")
async def unlink(
    goal_id: str,
    message_id: str,
    ctx: AuthContext = Depends(require_scope("hub:goals")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.unlink_task(db, ctx, message_id, goal_id)
