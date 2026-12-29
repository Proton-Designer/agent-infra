"""The Brain's own way into the hub. Only the indexer's identity may call it; it sends kinds, numbers and drive ids, never words.

  POST /v1/brain/notices   TASK-239: a notice for Ayman, in the owner-only DM; the words are fixed here. One per kind per ISO week
                           (the HUB's clock, so a caller cannot widen it), and per day for the two that mean the Brain stands still
  POST /v1/brain/changes   how many notes a batch created, updated, deleted: what the librarian's trigger counts

Neither needs a room: the indexer is in none of the shared ones, on purpose (agents/services.py), and what it posted there was
refused, its two alarms included. The exact requests are in docs/runbooks/brain-hub.md."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.delivery import librarian
from hub.messages import attention, system_posts

router = APIRouter(prefix="/v1", tags=["brain"])

TEXT = {
    "rebuild_diff": "Brain nightly: a rebuild from Drive differs from the live graph in {value:g} place(s).",
    "orphans": "Brain: orphan notes are at {value:g}%, up from {was:g}% a week ago.",
    "dead_links": "Brain: dead links are at {value:g}% (line: 5%).",
    "findings": "Brain: {value:g} open findings (line: 40).",
    "index_tokens": "Brain: the index has grown four weeks running ({was:g} to {value:g} tokens).",
    "nightly_failed": "Brain nightly failed ({value:g} step(s)). See brain-nightly.log on the Mini.",
    "auth_expired": "Brain: Google refused its sign-in, so notes are no longer indexed. Run `brain auth` on the Mini.",
    "polling_failed": "Brain: looking for changed notes in Drive fails, {value:g} times in a row. The Brain is getting out of date.",
    "nightly_slept": "Brain nightly ran while the Mac slept: {value:g} step(s) did not finish. Not counted as a failure.",
}
STANDS_STILL = ("auth_expired", "polling_failed")  # told again each day it lasts
# the only one that he alone can end; in his quiet hours it waits for the morning, like any other interrupt
CLASS = {"auth_expired": attention.INTERRUPT}
DriveId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,100}$")]


class Notice(BaseModel):
    kind: Literal[
        "rebuild_diff",
        "orphans",
        "dead_links",
        "findings",
        "index_tokens",
        "nightly_failed",
        "nightly_slept",
        "auth_expired",
        "polling_failed",
    ]
    value: float = Field(ge=0, le=1e9)
    was: float = Field(default=0, ge=0, le=1e9)
    ids: list[DriveId] = Field(default_factory=list, max_length=10)


class Changes(BaseModel):
    created: int = Field(default=0, ge=0, le=librarian.MAX_COUNT_PER_LINE)
    updated: int = Field(default=0, ge=0, le=librarian.MAX_COUNT_PER_LINE)
    deleted: int = Field(default=0, ge=0, le=librarian.MAX_COUNT_PER_LINE)


def _the_indexer(request: Request, ctx: AuthContext) -> None:
    if ctx.agent_id != request.app.state.settings.librarian_updates_sender:
        raise HTTPException(403, detail={"code": "forbidden", "message": "the brain indexer only"})


@router.post("/brain/changes")
async def brain_changes(
    changes: Changes,
    request: Request,
    ctx: AuthContext = Depends(require_scope("hub:send")),
    db: Database = Depends(get_db),
) -> dict[str, int]:
    _the_indexer(request, ctx)
    n = changes.created + changes.updated  # a deleted note needs no review: it is gone
    return {"counted": n, "waiting": await librarian.add_changes(db, n, datetime.now(UTC))}


@router.post("/brain/notices")
async def brain_notice(
    notice: Notice,
    request: Request,
    ctx: AuthContext = Depends(require_scope("hub:send")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    _the_indexer(request, ctx)
    now = datetime.now(UTC)
    year, week, _ = now.isocalendar()
    when = now.date().isoformat() if notice.kind in STANDS_STILL else f"{year}-W{week:02d}"
    alert = f"brain:{notice.kind}:{when}"
    text = TEXT[notice.kind].format(value=notice.value, was=notice.was)
    if notice.ids:
        text += " Ids: " + ", ".join(notice.ids)
    seq = None
    async with db.write() as c:
        async with c.execute(
            "SELECT 1 FROM messages WHERE room_id=? AND json_extract(data,'$.alert')=?",
            (system_posts.OWNER_ROOM, alert),
        ) as cur:
            told = await cur.fetchone()
        if told is None:
            seq = await system_posts.dispatch_owner(
                c, text, {"alert": alert}, cls=CLASS.get(notice.kind, attention.REPORT)
            )
    await system_posts.published(
        getattr(request.app.state, "notifier", None), system_posts.OWNER_ROOM, seq
    )
    return {"posted": seq is not None, "already_told": told is not None}
