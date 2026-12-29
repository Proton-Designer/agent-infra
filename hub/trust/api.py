"""REST for marks, speakers and taps. Private app only; 404 while trust_mode is off."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, StrictBool

from hub.auth.deps import AuthContext, current_agent, get_db, require_scope
from hub.db.conn import Database
from hub.rooms.errors import HubError
from hub.trust import service


async def _on(db: Database = Depends(get_db)) -> None:
    if await service.mode(db) == "off":
        raise HubError(404, {"code": "not_found", "message": "trust_mode is off"})


async def _owner(
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> AuthContext:
    if not service.is_owner(ctx):
        await service.refuse(db, ctx, "trust.deny", request.url.path)
    return ctx


router = APIRouter(prefix="/v1/trust", tags=["trust"], dependencies=[Depends(_on)])


class Speakers(BaseModel):
    ids: list[str] = Field(max_length=50)


class Answer(BaseModel):
    yes: StrictBool


@router.get("", dependencies=[Depends(_owner)])
async def status(db: Database = Depends(get_db)) -> dict[str, Any]:
    return {"mode": await service.mode(db), "marks": await service.counts(db)}


@router.get("/marks/{message_id}")
async def mark(
    message_id: str,
    ctx: AuthContext = Depends(require_scope("hub:read")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """`outside` is what the hub goes by (always false in shadow mode); `mark` is what the sweep found."""
    if ctx.tier not in ("owner", "local"):
        raise HubError(403, "local agents only")
    seen = await db.fetchone(
        "SELECT 1 FROM messages m WHERE m.id=? AND (? OR EXISTS"
        " (SELECT 1 FROM members x WHERE x.room_id=m.room_id AND x.agent_id=?))",
        (message_id, ctx.tier == "owner", ctx.agent_id),
    )
    if seen is None:
        raise HubError(404, "message not found")
    async with db.write() as c:
        outside = await service.is_outside(c, message_id)
    return {
        "message_id": message_id,
        "outside": outside,
        "mark": await service.mark(db, message_id),
    }


@router.get("/speakers", dependencies=[Depends(_owner)])
async def get_speakers(db: Database = Depends(get_db)) -> dict[str, Any]:
    return {"ids": await service.speakers(db)}


@router.put("/speakers")
async def put_speakers(
    body: Speakers, ctx: AuthContext = Depends(_owner), db: Database = Depends(get_db)
) -> dict[str, Any]:
    return {"ids": await service.set_speakers(db, ctx, body.ids)}


@router.get("/taps", dependencies=[Depends(_owner)])
async def list_taps(db: Database = Depends(get_db)) -> dict[str, Any]:
    return {"taps": await service.open_taps(db, datetime.now(UTC))}


@router.post("/taps/{tap_id}/answer")
async def answer(
    tap_id: str,
    body: Answer,
    ctx: AuthContext = Depends(_owner),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    return await service.answer_tap(db, ctx, tap_id, body.yes, datetime.now(UTC))
