"""REST for owners (hub/owners/service.py). Private app only; 404 while `owners_mode` is off."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from hub.auth.deps import AuthContext, current_agent, require_scope
from hub.owners.service import NOTE_MAX, OUTCOME_MAX, TARGET_MAX, Owners, Route
from hub.rooms.errors import HubError

router = APIRouter(prefix="/v1/items", tags=["items"])


async def get_owners(request: Request) -> Owners:
    owners = getattr(request.app.state, "owners", None)
    if owners is None or await owners.mode() == "off":
        raise HubError(404, "Not Found")
    return owners


# the switch is looked at first: off, a caller learns nothing about scopes either
Service = Annotated[Owners, Depends(get_owners)]
Agent = Annotated[AuthContext, Depends(require_scope("hub:send"))]
Anyone = Annotated[AuthContext, Depends(current_agent)]


class ReportBody(BaseModel):
    ids: list[tuple[str, str]] = Field(default_factory=list, max_length=5)
    kind: str = "report"
    note: str = Field(default="", max_length=4 * NOTE_MAX)


class TurnBody(BaseModel):
    turn: int


class HeldBody(TurnBody):
    token: str = Field(max_length=200)


class ClaimBody(HeldBody):
    act: str
    target: str = Field(max_length=TARGET_MAX)


class FinishBody(HeldBody):
    outcome: str = Field(max_length=4 * OUTCOME_MAX)
    needs_him: bool = False


class RefuseBody(TurnBody):
    token: str | None = Field(default=None, max_length=200)


class RouteBody(BaseModel):
    agent_id: str
    can: list[str] = Field(default_factory=list, max_length=20)


class RoutesBody(BaseModel):
    routes: list[RouteBody] = Field(max_length=20)


def _now() -> datetime:
    return datetime.now(UTC)


@router.get("/mine")
async def mine(
    owners: Service, ctx: Annotated[AuthContext, Depends(require_scope("hub:read"))]
) -> dict[str, Any]:
    return {"items": await owners.mine(ctx)}


@router.post("/report")
async def report(owners: Service, ctx: Agent, body: ReportBody) -> dict[str, Any]:
    return await owners.report(ctx, body.ids, body.kind, body.note, _now())


@router.get("/routes")
async def routes(owners: Service, ctx: Anyone) -> dict[str, Any]:
    return {"routes": await owners.routes(ctx)}


@router.put("/routes/{area}")
async def set_routes(owners: Service, ctx: Anyone, area: str, body: RoutesBody) -> dict[str, Any]:
    await owners.set_routes(ctx, area, [Route(r.agent_id, frozenset(r.can)) for r in body.routes])
    return {"routes": await owners.routes(ctx)}


@router.post("/{item_id}/accept")
async def accept(owners: Service, ctx: Agent, item_id: str, body: TurnBody) -> dict[str, Any]:
    return await owners.accept(ctx, item_id, body.turn, _now())


@router.post("/{item_id}/claim")
async def claim(owners: Service, ctx: Agent, item_id: str, body: ClaimBody) -> dict[str, Any]:
    return await owners.claim_action(
        ctx, item_id, body.turn, body.token, body.act, body.target, _now()
    )


@router.post("/{item_id}/finish")
async def finish(owners: Service, ctx: Agent, item_id: str, body: FinishBody) -> dict[str, Any]:
    return await owners.finish(
        ctx, item_id, body.turn, body.token, body.outcome, _now(), needs_him=body.needs_him
    )


@router.post("/{item_id}/refuse")
async def refuse(owners: Service, ctx: Agent, item_id: str, body: RefuseBody) -> dict[str, Any]:
    await owners.refuse(ctx, item_id, body.turn, _now(), body.token)
    return {"item_id": item_id, "refused": True}


@router.post("/{item_id}/second-opinion")
async def second_opinion(owners: Service, ctx: Anyone, item_id: str) -> dict[str, Any]:
    return {"item_id": item_id, "asked": await owners.second_opinion(ctx, item_id, _now())}
