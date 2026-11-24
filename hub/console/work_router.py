"""The old Work board is retired (TASK-162, Ayman 2026-11-24): the goals/task kanban is gone, Directives (teams_router) is the Work page.
Its old URLs redirect there so a bookmark or a stale tab lands somewhere useful. The hub's task API and MCP tools are untouched: agents
still create, claim and complete tasks; tasks that belong to no team show in "Loose tasks" on Directives."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import RedirectResponse

router = APIRouter(prefix="/dashboard", tags=["console"], include_in_schema=False)


@router.get("/work/board")
@router.get("/fragments/work")
async def retired_board() -> RedirectResponse:
    return RedirectResponse("/dashboard/work", status_code=303)
