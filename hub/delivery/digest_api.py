"""GET /v1/digest (TASK-229): the standup digest, for the owner and admins (it spans every agent)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.delivery import digest
from hub.rooms.errors import HubError
from hub.teams import common as cm

router = APIRouter(tags=["digest"])


@router.get("/v1/digest")
async def get_digest(
    since: str = Query(default="24h", max_length=8),
    agent: str | None = Query(default=None, max_length=64),
    team: str | None = Query(default=None, max_length=80),
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not (cm.is_owner(ctx) or cm.is_admin(ctx)):
        raise HubError(403, "only the owner or an admin reads the digest")
    return await digest.build(db, since=since, agent=agent, team=team)
