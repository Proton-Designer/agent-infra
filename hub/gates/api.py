"""EVIDENCE-GATES: the admin API (the owner's token). 404 while HUB_EVIDENCE_GATES is off."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.gates import service as gates

router = APIRouter(prefix="/v1/gates", tags=["gates"])


class Mode(BaseModel):
    mode: str = Field(max_length=10)
    agent: str = Field(default="", max_length=64)


def _on() -> None:
    if not gates.ON:
        raise HTTPException(
            404, detail={"code": "not_found", "message": "HUB_EVIDENCE_GATES is off"}
        )


def since(hours: int) -> str:
    at = datetime.now(UTC) - timedelta(hours=hours)
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@router.get("", dependencies=[Depends(_on)])
async def overview(
    hours: int = Query(default=24, ge=1, le=720),
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return {"gates": await gates.overview(db, since(hours)), "hours": hours}


@router.put("/{gate}", dependencies=[Depends(_on)])
async def set_mode(
    gate: str,
    body: Mode,
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    try:
        await gates.set_mode(db, ctx.agent_id, gate, body.mode, body.agent)
    except gates.GateError as e:
        raise HTTPException(422, detail={"code": "invalid", "message": str(e)}) from e
    return {"gate": gate, "agent": body.agent, "mode": body.mode}
