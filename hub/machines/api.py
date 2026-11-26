"""TASK-203 REST: PUT /v1/machines/{host}/metrics (that host's supervisor, or owner/admin), GET /v1/machines (owner/admin)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, Depends

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.machines import service
from hub.rooms.errors import HubError
from hub.teams import common as cm

router = APIRouter(tags=["machines"])


@router.put("/v1/machines/{host}/metrics")
async def put_metrics(
    host: str,
    body: dict[str, Any] = Body(...),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.report(db, ctx, host, body.get("metrics"))


@router.get("/v1/machines")
async def get_machines(
    ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    if not (cm.is_owner(ctx) or cm.is_admin(ctx)):
        raise HubError(403, "only the owner or an admin reads machine health")
    return {"machines": await service.list_machines(db)}
