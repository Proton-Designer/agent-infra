"""EVIDENCE-GATES: the admin API (the owner's token). 404 while HUB_EVIDENCE_GATES is off."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, current_agent, get_db, require_scope
from hub.db.conn import Database
from hub.gates import admissions, evidence, recorder
from hub.gates import service as gates

router = APIRouter(prefix="/v1/gates", tags=["gates"])
evidence_router = APIRouter(tags=["gates"])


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


class Said(BaseModel):
    said: list[str] = Field(min_length=1, max_length=10)  # labels only, never the message
    session: str = Field(default="", max_length=100)


@router.post("/admission", dependencies=[Depends(_on)])
async def admission(
    body: Said,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """The plugin's Stop hook: this session's final message admits to something (`admissions.PATTERNS` labels)."""
    verdict = await admissions.check(
        db, request.app.state.notifier, ctx.agent_id, body.said, session=body.session
    )
    return {"block": verdict.blocked, "message": verdict.message if verdict.blocked else ""}


class Rows(BaseModel):
    rows: list[dict[str, Any]] = Field(max_length=evidence.ROWS_MAX)
    recorder: dict[str, Any] | None = None  # the hook's own state (hub/gates/recorder.py)


@evidence_router.post("/v1/evidence", dependencies=[Depends(_on)])
async def record(
    body: Rows,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """The session's hooks: what this agent ran and changed. Only ever about itself (the token says who)."""
    skipped: list[int] = []
    kept = await evidence.add(db, ctx.agent_id, body.rows, body.recorder, skipped)
    return {"kept": kept, "skipped": skipped}


class Claimed(BaseModel):
    claims: list[str] = Field(min_length=1, max_length=5)
    session: str = Field(max_length=100)


@router.post("/claims", dependencies=[Depends(_on)])
async def claims(
    body: Claimed,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """The plugin's Stop hook: the final message claims these; does this session's ledger say otherwise?"""
    verdict = await evidence.on_claims(
        db, request.app.state.notifier, ctx.agent_id, body.session, body.claims
    )
    return {"block": verdict.blocked, "message": verdict.message if verdict.blocked else ""}


@router.get("", dependencies=[Depends(_on)])
async def overview(
    hours: int = Query(default=24, ge=1, le=720),
    ctx: AuthContext = Depends(require_scope("admin")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return {
        "gates": await gates.overview(db, since(hours)),
        "recorders": await recorder.overview(db),
        "hours": hours,
    }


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
