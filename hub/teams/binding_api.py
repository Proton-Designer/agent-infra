"""PIPELINE-TRUTH B: the git hook's and `hub-card`'s one endpoint (plain HTTP: no MCP tool, nothing in any session's context).
404 while HUB_PIPELINE_TRUTH is off."""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.teams import binding, truth

router = APIRouter(tags=["pipeline"])


class Branch(BaseModel):
    op: Literal["commit", "new", "bind"] = "commit"
    repo: str = Field(max_length=400)
    branch: str = Field(max_length=120)
    sha: str = Field(max_length=40)
    cards: list[str] = Field(default_factory=list, max_length=5)
    none: bool = False
    patch_id: str = Field(default="", max_length=40)
    task_id: str = Field(default="", max_length=64)
    title: str = Field(default="", max_length=200)


@router.post("/v1/pipeline/branch")
async def branch(
    body: Branch,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not truth.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_PIPELINE_TRUTH is off"}
        )
    state = request.app.state
    where = (body.repo, body.branch, body.sha)
    if body.op == "new":
        return await binding.new(db, state, ctx, *where, body.title)
    if body.op == "bind":
        return await binding.bind(db, state, ctx, *where, body.task_id)
    return await binding.commit(
        db, state, ctx, *where, cards=body.cards, none=body.none, patch_id=body.patch_id
    )
