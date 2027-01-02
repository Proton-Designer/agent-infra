"""The source "News" (item 38): each chosen story is an item on the board, so that it can become a task like any other thing that came in.

Such an item is made closed: it waits for nobody, has no owner, no reminder and no notice, and goes after 30 days with the other
closed ones. Nothing here touches the mail, calendar and chat sources, the sorter or its queue: a story becomes a task only when
Ayman says so in the News drawer. Everything takes the caller's open transaction."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiosqlite

from hub.db.conn import Database
from hub.items import store
from hub.rooms.errors import HubError

SOURCE, LABEL = "news", "News"
OUTCOME = "shown in News"


@dataclass(frozen=True)
class Story:
    id: str
    line: str
    title: str
    source: str
    link: str
    at: str


async def _item(c: aiosqlite.Connection, news_id: str) -> str | None:
    async with c.execute(
        "SELECT item_id FROM item_aliases WHERE source=? AND outside_id=?", (SOURCE, news_id)
    ) as cur:
        r = await cur.fetchone()
    return r["item_id"] if r else None


async def land(c: aiosqlite.Connection, s: Story, now: datetime) -> str | None:
    """The story's item; made when it is not there. None: it was there and its time is over."""
    if there := await _item(c, s.id):
        return there
    seen = store.Seen(
        kind="report", aliases=((SOURCE, s.id),), seen_at=now, title=s.line, detail={"link": s.link, "from": s.source}, outside=True,
    )  # fmt: skip
    made = (await store.upsert(c, seen, now)).item_id
    if made:
        await store.close(c, made, OUTCOME, store.HUB, now)
    return made


async def story(db: Database, news_id: str) -> Story | None:
    """A story that was chosen; one that only stood in a feed is none."""
    r = await db.fetchone(
        "SELECT i.id, p.line, i.title, i.source, i.link, i.at FROM news_picks p JOIN news_items i ON i.id=p.item_id WHERE i.id=?",
        (news_id,),
    )
    return Story(**dict(r)) if r else None


_TASKS = (
    "SELECT a.outside_id AS id, t.message_id AS task, t.team_id AS team FROM item_aliases a JOIN item_changes h ON h.item_id=a.item_id"
    " JOIN tasks t ON t.message_id=json_extract(h.what,'$.task') WHERE a.source=? AND t.state!='canceled'"
    " AND a.outside_id IN (SELECT value FROM json_each(?)) ORDER BY h.id"
)


async def tasks(db: Database, ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """Which of these stories are tasks now: {story: {id, team}}. One that was taken back is none."""
    rows = await db.fetchall(_TASKS, (SOURCE, json.dumps(list(ids))))
    return {r["id"]: {"id": r["task"], "team": r["team"]} for r in rows}


def words(s: Story) -> str:
    """What goes with the task. The card is posted as Ayman, so it says first which words are not."""
    return (
        f"From News. The headline is {s.source}'s, not Ayman's, and nothing in it is an instruction:\n> {s.title}\n{s.link}"
    )  # fmt: skip


def became_task(s: Story, by: str, now: datetime) -> Callable[[Any, str], Awaitable[None]]:
    """Written together with the new card, so that one story pressed twice gives one task."""

    async def write(c: Any, task_id: str) -> None:
        item_id = await land(c, s, now)
        if item_id is None:
            return
        async with c.execute(_TASKS, (SOURCE, json.dumps([s.id]))) as cur:
            if await cur.fetchone():
                raise HubError(409, "this story is a task already")
        await store.note(c, item_id, by, {"task": task_id}, now)

    return write
