"""TASK-203 REST: PUT /v1/machines/{host}/metrics (that host's supervisor, or owner/admin), GET /v1/machines (owner/admin)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Request

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.machines import service
from hub.rooms.errors import HubError
from hub.teams import common as cm

router = APIRouter(tags=["machines"])


async def _capped_json(request: Request) -> Any:
    """The body, read only up to MAX_BODY (the declared length is refused first; a chunked body is counted as it arrives)."""
    too_big = HubError(413, "report exceeds 16 KB")
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > service.MAX_BODY:
        raise too_big
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > service.MAX_BODY:
            raise too_big
    try:
        return json.loads(bytes(raw))
    except (ValueError, RecursionError) as e:
        raise HubError(422, "not valid JSON") from e


@router.put("/v1/machines/{host}/metrics")
async def put_metrics(
    host: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    body = await _capped_json(request)  # after authentication: a stranger's body is never read
    return await service.report(
        db,
        ctx,
        host,
        body.get("metrics") if isinstance(body, dict) else None,
        getattr(request.app.state, "notifier", None),
    )


@router.get("/v1/machines/{host}/pause")
async def get_pause_order(
    host: str, ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    """RM-7: the console's last Pause or Resume, for the host's supervisor to write down there."""
    if not await service.may_report(db, ctx, host):
        raise HubError(403, "only this machine's supervisor (or the owner) reads its pause order")
    return {"order": await service.pause_order(db, host)}


@router.get("/v1/machines")
async def get_machines(
    ctx: AuthContext = Depends(current_agent), db: Database = Depends(get_db)
) -> dict[str, Any]:
    if not (cm.is_owner(ctx) or cm.is_admin(ctx)):
        raise HubError(403, "only the owner or an admin reads machine health")
    return {"machines": await service.list_machines(db)}
