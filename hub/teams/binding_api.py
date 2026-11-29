"""PIPELINE-TRUTH B: the git hook's and `hub-card`'s one endpoint (plain HTTP: no MCP tool, nothing in any session's context).
404 while HUB_PIPELINE_TRUTH is off."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.teams import binding, blocking, truth
from hub.teams import common as cm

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


@router.post("/v1/teams/{team}/pipeline-history")
async def history(
    team: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    """Owner or this team's lead: what is on main of the team's repository now is history, not drift."""
    if not truth.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_PIPELINE_TRUTH is off"}
        )
    t = await cm.visible_team(db, ctx, team)
    await cm.need_manage(db, ctx, t)
    repo = Path(str(t["home_dir"] or "")).name
    if not repo:
        raise HTTPException(409, detail={"code": "conflict", "message": "the team has no folder"})
    await truth.mark_history(db, ctx.agent_id, repo)
    return {"repo": repo}


class Check(BaseModel):
    point: Literal["commit", "merge"]
    repo: str = Field(max_length=400)
    branch: str = Field(max_length=120)
    cards: list[str] = Field(default_factory=list, max_length=10)
    none: bool = False
    merged: list[str] = Field(default_factory=list, max_length=blocking.MAX_MERGED)


@router.post("/v1/pipeline/check")
async def check(
    body: Check,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """PIPELINE-TRUTH F: the commit-msg hook asks before git commits. The gate's mode decides; off or observe never blocks."""
    notifier = request.app.state.notifier
    if cm.is_owner(ctx):
        return {"block": False, "line": ""}
    if body.point == "merge":
        return await blocking.merge(db, notifier, ctx.agent_id, body.cards, body.none, body.merged)
    return await blocking.commit(
        db, notifier, ctx.agent_id, body.repo, body.branch, body.cards, body.none
    )
