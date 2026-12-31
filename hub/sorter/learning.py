"""What the sorter learns from Ayman, and what of it a session is shown.

- A correction (`sort_examples`) comes from the Trial tab, from "bring back", and by itself when Ayman moves a project the sorter
  found to another domain (`follow`; taking the move back takes the correction back).
- `corrections` picks those about the same words, sender or conversation; `of_sender` counts where a sender's messages went.
- `rules` are Ayman's own words, for the sorter and for the scratch pad's Haiku.

Nothing here changes a result, a project or a domain. `forget` ends one correction."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.domains import service as domains
from hub.items.store import iso, when
from hub.messages import system_posts
from hub.rooms.errors import HubError
from hub.sorter import check
from hub.sorter.likeness import words
from hub.sorter.ports import Conversation

RULES_KEY, RULES_MAX = "sorter_rules", 1500
LOOK_AT = 2000  # newest corrections that are compared
WORDS_OF = 6000  # characters of a conversation that are compared
PLACES = 5  # of one sender
SAME_THREAD, SAME_SENDER = 6, 3  # as many shared words
FOLLOWS = 20  # results of one project that a move corrects


# ---- what a session is shown ----------------------------------------------------------------------
async def corrections(
    db: Database, conversations: Sequence[Conversation], limit: int
) -> tuple[dict[str, Any], ...]:
    """Those that fit best first; of equal ones those of the same source, then the newest."""
    rows = await db.fetchall(
        "SELECT e.about, e.domain_id, e.project_id, e.verdict, e.source_id, r.sender, r.thread_id FROM sort_examples e"
        " LEFT JOIN sort_results r ON r.id = e.result_id WHERE e.active=1 ORDER BY e.at DESC, e.id DESC LIMIT ?",
        (LOOK_AT,),
    )
    mine: frozenset[str] = frozenset()
    senders, threads, sources = set(), set(), set()
    for conv in conversations:
        text = " ".join(f"{m.title[:400]} {m.text[:WORDS_OF]}" for m in conv.messages)
        mine |= words(text[:WORDS_OF])
        sources.add(conv.source_id)
        senders.add((conv.source_id, check.sender(conv)))
        threads |= {(conv.source_id, m.thread_id) for m in conv.messages}

    def fit(r: Any) -> int:
        n = len(mine & words(r["about"]))
        if (r["source_id"], r["thread_id"]) in threads:
            n += SAME_THREAD
        if r["sender"] and (r["source_id"], r["sender"]) in senders:
            n += SAME_SENDER
        return n

    best = sorted(rows, key=lambda r: (-fit(r), r["source_id"] not in sources))[:limit]
    return tuple(
        {k: r[k] for k in ("about", "domain_id", "project_id")}
        | ({"verdict": r["verdict"]} if r["verdict"] else {})
        for r in best
    )


async def of_sender(db: Database, source_id: str, sender: str) -> tuple[dict[str, Any], ...]:
    """Where this sender's earlier conversations went. One he called wrong counts where he put it, or not at all."""
    if not sender:
        return ()
    rows = await db.fetchall(
        "SELECT CASE WHEN e.id IS NULL THEN r.verdict WHEN e.verdict='skip' THEN 'skip' WHEN r.verdict IN ('skip','unclear')"
        " THEN 'task' ELSE r.verdict END AS verdict,"
        " CASE WHEN e.verdict='skip' THEN NULL ELSE COALESCE(e.domain_id, r.domain_id) END AS domain_id,"
        " COUNT(*) AS times, SUM(e.id IS NOT NULL OR COALESCE(r.mark='right', 0)) AS confirmed"
        " FROM sort_results r LEFT JOIN sort_examples e ON e.result_id=r.id AND e.active=1"
        " WHERE r.source_id=? AND r.sender=? AND (r.mark IS NOT 'wrong' OR (e.id IS NOT NULL AND e.verdict IS NOT 'keep'))"
        " GROUP BY 1, 2 ORDER BY confirmed DESC, times DESC, 1, 2 LIMIT ?",
        (source_id, sender, PLACES),
    )
    return tuple(dict(r) for r in rows)


async def rules(db: Database) -> str:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (RULES_KEY,))
    return row["value"] if row else ""


# ---- learning by itself ---------------------------------------------------------------------------
async def _teach(
    c: aiosqlite.Connection,
    r: Any,
    now: datetime,
    *,
    domain_id: str | None = None,
    project_id: str | None = None,
    verdict: str | None = None,
    moved: bool = False,
    replaced: str | None = None,
    mark_before: str | None = None,
) -> None:
    await c.execute("UPDATE sort_examples SET active=0 WHERE result_id=? AND active=1", (r["id"],))
    await c.execute(
        "INSERT INTO sort_examples(id, result_id, source_id, about, domain_id, project_id, verdict, at, moved, replaced, mark_before)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (new_id(), r["id"], r["source_id"], r["summary"], domain_id, project_id, verdict, iso(now), int(moved), replaced, mark_before),
    )  # fmt: skip


async def keep(c: aiosqlite.Connection, r: Any, now: datetime) -> None:
    """Brought back: messages like it are never skipped."""
    await _teach(c, r, now, domain_id=r["domain_id"], verdict="keep")


async def follow(
    db: Database, ctx: AuthContext, project_id: str, was: str | None, now: datetime
) -> str:
    """After a change or an undo of a project the sorter found, which was in the domain `was`: when it is in another one now, what it
    was made of teaches that domain. Back where the sorter had put it, what the move taught goes again and what it had replaced
    counts again; a correction he made himself is never ended here. The domain's path when something is learned, else ""."""
    _only_him(ctx)
    async with db.write() as c:
        p = await _one(
            c, "SELECT domain_id, found_by FROM project_info WHERE goal_id=?", (project_id,)
        )
        tree = {d.id: d.path for d in await domains.tree(c)}
        if p is None or p["found_by"] != "sorter" or p["domain_id"] == was:
            return ""
        to = p["domain_id"] if p["domain_id"] in tree else None
        async with c.execute(
            "SELECT * FROM sort_results WHERE project_id=? AND landed=1 ORDER BY sorted_at DESC, id DESC LIMIT ?",
            (project_id, FOLLOWS),
        ) as cur:
            rows = list(await cur.fetchall())
        learned = False
        for r in rows:
            had = await _one(
                c,
                "SELECT id, domain_id, moved, replaced, mark_before FROM sort_examples WHERE result_id=? AND active=1",
                (r["id"],),
            )
            by_move = had is not None and bool(had["moved"])
            if to is None or (to == r["domain_id"] and r["verdict"] != "unclear"):
                if had is not None and by_move:
                    await c.execute("UPDATE sort_examples SET active=0 WHERE id=?", (had["id"],))
                    await c.execute(
                        "UPDATE sort_examples SET active=1 WHERE id=?", (had["replaced"],)
                    )
                    await _mark(c, r["id"], had["mark_before"], now)
                continue
            learned = True
            if had is None or had["domain_id"] != to:
                replaced, mark = (had["id"] if had is not None else None), r["mark"]
                if had is not None and by_move:  # moved on: what counted before the first move
                    replaced, mark = had["replaced"], had["mark_before"]
                await _teach(
                    c, r, now, domain_id=to, project_id=project_id, moved=True, replaced=replaced, mark_before=mark,
                )  # fmt: skip
                await _mark(c, r["id"], "wrong", now)
        if learned:
            await audit(c, ctx.agent_id, "sorter.learn", project_id, {"by": "move"})
        return tree[to] if learned and to else ""


async def _mark(c: aiosqlite.Connection, result_id: str, word: str | None, now: datetime) -> None:
    await c.execute(
        "UPDATE sort_results SET mark=?, marked_at=? WHERE id=?",
        (word, iso(now) if word else None, result_id),
    )


# ---- what it learned, for him ----------------------------------------------------------------------
@dataclass(frozen=True)
class Learned:
    id: str
    about: str  # outside words
    sender: str  # outside words
    verdict: str | None
    domain_id: str | None
    at: str


async def learned(db: Database, limit: int = 200) -> list[Learned]:
    rows = await db.fetchall(
        "SELECT e.id, e.about, COALESCE(r.sender, '') AS sender, e.verdict, e.domain_id, e.at FROM sort_examples e"
        " LEFT JOIN sort_results r ON r.id=e.result_id WHERE e.active=1 ORDER BY e.at DESC, e.id DESC LIMIT ?",
        (limit,),
    )
    return [Learned(**dict(r)) for r in rows]


async def forget(db: Database, ctx: AuthContext, example_id: str) -> None:
    _only_him(ctx)
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE sort_examples SET active=0 WHERE id=? AND active=1", (example_id,)
        )
        if not cur.rowcount:
            raise HubError(404, "it is no longer there")
        await audit(c, ctx.agent_id, "sorter.forget", example_id)


async def set_rules(db: Database, ctx: AuthContext, text: str, now: datetime) -> str:
    _only_him(ctx)
    text = text.replace("\r\n", "\n").strip()
    if len(text) > RULES_MAX:
        raise HubError(422, f"at most {RULES_MAX:,} characters")
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?) ON CONFLICT(key) DO UPDATE"
            " SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
            (RULES_KEY, text, iso(now), ctx.agent_id),
        )
        await audit(c, ctx.agent_id, "sorter.rules", RULES_KEY)
    return text


@dataclass(frozen=True)
class Week:
    monday: str  # a date, Chicago
    marked: int
    right: int


async def weeks(db: Database, now: datetime, tz: str, n: int = 8) -> list[Week]:
    """How often it was right, week by week, the newest first: of what was sorted in that week and marked since."""
    zone = ZoneInfo(tz)
    today = now.astimezone(zone).date()
    first = today - timedelta(days=today.weekday() + 7 * (n - 1))
    since = datetime(first.year, first.month, first.day, tzinfo=zone)
    got: dict[str, list[int]] = {}
    for r in await db.fetchall(
        "SELECT sorted_at, mark FROM sort_results WHERE mark IS NOT NULL AND sorted_at >= ?",
        (iso(since),),
    ):
        at = when(r["sorted_at"])
        if at is None:
            continue
        day = at.astimezone(zone).date()
        week = got.setdefault((day - timedelta(days=day.weekday())).isoformat(), [0, 0])
        week[0] += 1
        week[1] += r["mark"] == "right"
    return [Week(k, *v) for k, v in sorted(got.items(), reverse=True)]


# ---- helpers ---------------------------------------------------------------------------------------
def _only_him(ctx: AuthContext) -> None:
    if ctx.agent_id != system_posts.OWNER or ctx.kind != "human":
        raise HubError(403, "only Ayman can do this")


async def _one(c: aiosqlite.Connection, sql: str, args: Sequence[Any] = ()) -> aiosqlite.Row | None:
    async with c.execute(sql, args) as cur:
        return await cur.fetchone()
