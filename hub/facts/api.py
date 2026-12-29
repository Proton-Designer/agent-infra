"""REST for facts (Brain + Board, revised). Private app only; 404 while facts are off.

`app.state.facts` holds the Config (hub/facts/service.py); without it only hub_state `facts_mode` can switch this on."""

from __future__ import annotations

from dataclasses import asdict
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import AwareDatetime, BaseModel, Field

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.facts import card, service
from hub.facts.rules import Category, Kind
from hub.rooms.errors import HubError


def _config(request: Request) -> service.Config:
    return getattr(request.app.state, "facts", None) or service.Config()


async def _on(request: Request, db: Database = Depends(get_db)) -> None:
    if await service.mode(db, _config(request)) == "off":
        raise HubError(404, "facts are off")


router = APIRouter(prefix="/v1/facts", tags=["facts"], dependencies=[Depends(_on)])
Db = Annotated[Database, Depends(get_db)]
Cfg = Annotated[service.Config, Depends(_config)]
Sender = Annotated[AuthContext, Depends(require_scope("hub:send"))]
AnyReader = Annotated[AuthContext, Depends(require_scope("hub:read"))]


def _reader(ctx: AnyReader) -> AuthContext:
    if ctx.tier not in service.INSIDE:
        raise HubError(403, "this tier cannot read facts")
    return ctx


Reader = Annotated[AuthContext, Depends(_reader)]
Name = Annotated[str, Field(min_length=1, max_length=service.MAX_NAME)]


class RememberBody(BaseModel):
    subject: Name
    attribute: str = Field(min_length=1, max_length=40)
    value: str = Field(min_length=1, max_length=service.MAX_VALUE)
    category: Category = Category.OTHER
    kind: Kind = Kind.DECLARED
    quote: str = Field(default="", max_length=service.MAX_QUOTE)
    message_id: str | None = Field(default=None, max_length=64)
    origin: Literal["his_words", "system", "signed", "note", "guess", "outside"] = "guess"
    valid_from: AwareDatetime | None = None
    valid_to: AwareDatetime | None = None
    new_subject_kind: Literal["venture", "person", "place", "project", "other"] | None = None


class AnswerBody(BaseModel):
    answer: str = Field(min_length=1, max_length=100)


class ForgetBody(BaseModel):
    phrase: Name


class SpeakersBody(BaseModel):
    ids: list[str] = Field(max_length=50)


class SubjectBody(BaseModel):
    name: Name
    kind: Literal["venture", "person", "place", "project", "other"]
    aliases: list[Name] = Field(default=[], max_length=20)


def _now() -> datetime:
    return datetime.now(UTC)


@router.post("")
async def remember(body: RememberBody, ctx: Sender, db: Db, cfg: Cfg) -> dict[str, Any]:
    return await remembered(db, ctx, service.Remember(**dict(body)), _now(), cfg)


async def remembered(
    db: Database, ctx: AuthContext, said: service.Remember, now: datetime, cfg: service.Config
) -> dict[str, Any]:
    out = await service.remember(db, ctx, said, now, cfg)
    if (ctx.tier not in service.INSIDE or "hub:read" not in ctx.scopes) and out.result != "refused":
        # "confirmed" or "claim" would tell one that cannot read facts what is recorded
        return asdict(service.Outcome("noted", "thank you"))
    return asdict(out)


@router.get("")
async def current(ctx: AnyReader, db: Db, cfg: Cfg) -> dict[str, Any]:
    return await listed(db, ctx, cfg)


async def listed(db: Database, ctx: AuthContext, cfg: service.Config) -> dict[str, Any]:
    """Everything that is current; a public or external agent gets what the Now card shows and nothing else."""
    now = await _settled(db, cfg)
    if ctx.tier not in service.INSIDE:
        return {"facts": [card.as_json(f) for f in await card.card_facts(db, now)]}
    return {"facts": await service.current(db, now)}


@router.get("/subject/{name}")
async def subject(
    name: str, ctx: AnyReader, db: Db, cfg: Cfg, history: bool = False
) -> dict[str, Any]:
    return await about(db, ctx, name, history, cfg)


async def about(
    db: Database, ctx: AuthContext, name: str, history: bool, cfg: service.Config
) -> dict[str, Any]:
    _reader(ctx)
    now = await _settled(db, cfg)
    found = await service.subject_view(db, name, now, history)
    if found is None:
        near = [s["name"] for s in await service.find(db, name, now)]
        raise HubError(404, {"code": "not_found", "message": "unknown subject", "near": near})
    return found


async def _settled(db: Database, cfg: service.Config) -> datetime:
    now = _now()
    if await service.mode(db, cfg) == "on":
        await service.settle(db, now, cfg.tz)
    return now


@router.get("/questions")
async def questions(ctx: Reader, db: Db) -> dict[str, Any]:
    return {"questions": await service.questions(db, ctx)}


@router.post("/questions/{question_id}/answer")
async def answer(
    question_id: str, body: AnswerBody, ctx: Sender, db: Db, cfg: Cfg
) -> dict[str, Any]:
    return asdict(await service.answer(db, ctx, question_id, body.answer, _now(), cfg.tz))


@router.post("/undo/{change_id}")
async def undo(change_id: str, ctx: Sender, db: Db, cfg: Cfg) -> dict[str, Any]:
    return await service.undo(db, ctx, change_id, _now(), cfg.tz)


@router.post("/forget")
async def forget(body: ForgetBody, ctx: Sender, db: Db, cfg: Cfg) -> dict[str, Any]:
    return {"deleted": await service.forget(db, ctx, body.phrase, _now(), cfg.tz)}


@router.put("/speakers")
async def speakers(body: SpeakersBody, ctx: Sender, db: Db, cfg: Cfg) -> dict[str, Any]:
    return await service.set_speakers(db, ctx, body.ids, _now(), cfg.tz)


@router.post("/subjects", status_code=201)
async def subjects(body: SubjectBody, ctx: Sender, db: Db, cfg: Cfg) -> dict[str, Any]:
    return await service.add_subject(db, ctx, body.name, body.kind, body.aliases, _now(), cfg.tz)
