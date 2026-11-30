"""TASK-239: the one way the Brain's nightly job reaches Ayman. Only the indexer's own identity may call it, and it sends a kind,
numbers and drive ids: the words are fixed here. One notice per kind per ISO week (the HUB's clock, so a caller cannot widen it),
to the owner-only DM."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.messages import attention, system_posts

router = APIRouter(prefix="/v1", tags=["brain"])

TEXT = {
    "rebuild_diff": "Brain nightly: a rebuild from Drive differs from the live graph in {value:g} place(s).",
    "orphans": "Brain: orphan notes are at {value:g}%, up from {was:g}% a week ago.",
    "dead_links": "Brain: dead links are at {value:g}% (line: 5%).",
    "findings": "Brain: {value:g} open findings (line: 40).",
    "index_tokens": "Brain: the index has grown four weeks running ({was:g} to {value:g} tokens).",
    "nightly_failed": "Brain nightly failed ({value:g} step(s)). See brain-nightly.log on the Mini.",
    "nightly_slept": "Brain nightly ran while the Mac slept: {value:g} step(s) did not finish. Not counted as a failure.",
}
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
    ]
    value: float = Field(ge=0, le=1e9)
    was: float = Field(default=0, ge=0, le=1e9)
    ids: list[DriveId] = Field(default_factory=list, max_length=10)


@router.post("/brain/notices")
async def brain_notice(
    notice: Notice,
    request: Request,
    ctx: AuthContext = Depends(require_scope("hub:send")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if ctx.agent_id != request.app.state.settings.librarian_updates_sender:  # the indexer
        raise HTTPException(403, detail={"code": "forbidden", "message": "the brain indexer only"})
    year, week, _ = datetime.now(UTC).isocalendar()
    alert = f"brain:{notice.kind}:{year}-W{week:02d}"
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
            seq = await system_posts.dispatch_owner(c, text, {"alert": alert}, cls=attention.REPORT)
    await system_posts.published(
        getattr(request.app.state, "notifier", None), system_posts.OWNER_ROOM, seq
    )
    return {"posted": seq is not None, "already_told": told is not None}
