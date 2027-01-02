"""The Brain's own way into the hub. Only the indexer's identity may call it; it sends kinds, numbers and drive ids, never words.

  POST /v1/brain/notices   TASK-239: a notice for Ayman, in the owner-only DM; the words are fixed here. One per kind per ISO week
                           (the HUB's clock, so a caller cannot widen it). The two that mean the Brain stands still follow say_once and
                           stand under Needs you from the alarm until the kind `recovered`; `sweep` says the all-clear
  POST /v1/brain/changes   how many notes a batch created, updated, deleted: what the librarian's trigger counts

Neither needs a room: the indexer is in none of the shared ones, on purpose (agents/services.py), and what it posted there was
refused, its two alarms included. The exact requests are in docs/runbooks/brain-hub.md."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints

from hub.auth.deps import AuthContext, get_db, require_scope
from hub.console import timefmt
from hub.db.conn import Database
from hub.delivery import librarian
from hub.messages import attention, say_once, system_posts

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
    "graph_emptied": "Brain: the search index holds no note, though {value:g} files are known. Search finds next to nothing until it is rebuilt from Drive. It was not rebuilt by itself.",
    "graph_rebuilt": "Brain: the search index had been emptied and was rebuilt from Drive by itself. It holds {value:g} notes again.",
}
STANDS_STILL = (
    "auth_expired",
    "polling_failed",
)  # an outage: open until the indexer reports `recovered`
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
        "graph_emptied",
        "graph_rebuilt",
        "recovered",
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


async def _seed(c: Any, now: datetime) -> None:
    """An alarm that is open and has no record was told by a hub that kept none."""
    async with c.execute(
        "SELECT json_extract(data,'$.alert') AS alert, created_at FROM messages WHERE room_id=? AND sender_id='system'"
        " AND json_extract(data,'$.open')=1",
        (system_posts.OWNER_ROOM,),
    ) as cur:
        rows = list(await cur.fetchall())
    for r in rows:
        kind = str(r["alert"]).split(":")[1]
        if kind in STANDS_STILL:
            await say_once.seed(c, "brain", kind, min(now, datetime.fromisoformat(r["created_at"])))


async def _end_outage(db: Database, now: datetime) -> dict[str, Any]:
    """The indexer polls again. Each open alarm leaves Needs you at once (its alert now ends in `_recovered`); the line that says so
    comes once it has lasted (`sweep`). Nothing open: nothing changes, so the indexer may report this after every start."""
    async with db.write() as c:
        await _seed(c, now)
        await c.execute(
            "UPDATE messages SET data=json_set(json_remove(data,'$.open'), '$.alert',"
            " json_extract(data,'$.alert') || '_recovered')"
            " WHERE room_id=? AND sender_id='system' AND json_extract(data,'$.open')=1",
            (system_posts.OWNER_ROOM,),
        )
        for kind in STANDS_STILL:
            await say_once.good(c, "brain", kind, now, clear=False)  # not said yet
    return {"posted": False, "already_told": False}


async def _open_again(c: Any, kind: str) -> None:
    """It stands still again and is not said again: what he was told goes back under Needs you, in silence."""
    await c.execute(
        "UPDATE messages SET data=json_set(data,'$.open',1,'$.alert',"
        " replace(json_extract(data,'$.alert'),'_recovered','')) WHERE seq=(SELECT MAX(seq) FROM messages WHERE room_id=?"
        " AND sender_id='system' AND substr(json_extract(data,'$.alert'),1,?)=?)",
        (system_posts.OWNER_ROOM, len(f"brain:{kind}:"), f"brain:{kind}:"),
    )


async def sweep(db: Database, state: Any, at: datetime | None = None) -> None:
    """The all-clear, once for both kinds: the indexer has polled for 15 minutes without a new alarm."""
    at, over = at or datetime.now(UTC), []
    if not await say_once.owed(db, "brain"):
        return
    seq = None
    async with db.write() as c:
        async with c.execute(
            "SELECT 1 FROM messages WHERE room_id=? AND sender_id='system' AND json_extract(data,'$.open')=1",
            (system_posts.OWNER_ROOM,),
        ) as cur:
            if await cur.fetchone() is not None:
                return  # one of the two still stands: it does not work again
        for kind in STANDS_STILL:
            said = await say_once.good(c, "brain", kind, at)
            if said.tell:
                over.append(said.since)
        if over:
            began = timefmt.w12(datetime.fromtimestamp(min(over), UTC))
            seq = await system_posts.dispatch_owner(
                c,
                f"Brain: indexing works again. It stood still from {began}.",
                {"alert": f"brain:outage:{at.date().isoformat()}_recovered"},
                cls=attention.REPORT,
            )
    await system_posts.published(getattr(state, "notifier", None), system_posts.OWNER_ROOM, seq)


@router.post("/brain/notices")
async def brain_notice(
    notice: Notice,
    request: Request,
    ctx: AuthContext = Depends(require_scope("hub:send")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    _the_indexer(request, ctx)
    now = datetime.now(UTC)
    if notice.kind == "recovered":
        return await _end_outage(db, now)
    year, week, _ = now.isocalendar()
    outage = notice.kind in STANDS_STILL
    alert = f"brain:{notice.kind}:{now.date().isoformat() if outage else f'{year}-W{week:02d}'}"
    text = TEXT[notice.kind].format(value=notice.value, was=notice.was)
    if notice.ids:
        text += " Ids: " + ", ".join(notice.ids)
    seq = None
    async with db.write() as c:
        if outage:
            await _seed(c, now)
            told = not (await say_once.bad(c, "brain", notice.kind, now)).tell
            if told:
                await _open_again(c, notice.kind)
        else:
            async with c.execute(
                "SELECT 1 FROM messages WHERE room_id=? AND json_extract(data,'$.alert')=?",
                (system_posts.OWNER_ROOM, alert),
            ) as cur:
                told = await cur.fetchone() is not None
        if not told:
            seq = await system_posts.dispatch_owner(
                c,
                text,
                {"alert": alert, "open": 1} if outage else {"alert": alert},
                cls=CLASS.get(notice.kind, attention.REPORT),
            )
    await system_posts.published(
        getattr(request.app.state, "notifier", None), system_posts.OWNER_ROOM, seq
    )
    return {"posted": seq is not None, "already_told": told}
