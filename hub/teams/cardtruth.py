"""CARD-TRUTH B (Ayman 2026-12-04: root causes, not symptoms): which cards are not part of the active board and why.

HELD. A team that has been stopped for HELD_AFTER_S (7 days) or is archived is not working: its open cards (backlog, in progress,
blocked, review) are HELD (an archived team's at once), nothing is marked in the database: it is derived from the team's status, so they leave the aggregate boards
(`list_tasks` across teams, Needs you, Home), nobody is nagged about them (the forgotten/review sweeps only look at running and paused teams), and Ayman
gets ONE line (`line`, in the daily briefing) naming each stopped team and its held cards. The day the team runs again they are
simply back. The team's own pipeline view still lists them, flagged `held`.

JUNK. A card with no team, or whose team no longer exists, that has been open and untouched for JUNK_S (7 days) is nobody's: it is
archived (state canceled, noted, never deleted). New titleless ones cannot be made (hub.messages.service), a team card needs a team
(pipeline.add_task), and tasks posted without a team get their title written at creation.

DONE. A finished card (completed, failed, canceled) leaves the boards, their counts, the lists of the API and the agents' tools
DONE_DAYS after it last changed. A filter on reading, nothing is deleted: every list shows the older ones on request, and a card that is
reopened is an open card again."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks

HELD_AFTER_S = 7 * 86400
JUNK_S = 7 * 86400
OPEN = "('submitted','working','input_required','review')"
HELD_STATUSES = ("stopped", "archived")
DONE_DAYS = 7


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _days(since: str, at: datetime) -> int:
    return int((at - datetime.fromisoformat(since.replace("Z", "+00:00"))).total_seconds() // 86400)


async def held_teams(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    """Teams stopped for HELD_AFTER_S that still hold open cards: [{id, name, days, cards}], most cards first."""
    at = at or datetime.now(UTC)
    cut = _iso(at - timedelta(seconds=HELD_AFTER_S))
    rows = await db.fetchall(
        "SELECT m.id, m.name, COALESCE(m.status_at, m.updated_at) AS since, COUNT(t.message_id) AS cards FROM teams m JOIN tasks t ON t.team_id=m.id"
        f" WHERE m.status IN ('stopped','archived') AND COALESCE(m.status_at, m.updated_at) < ? AND t.state IN {OPEN}"
        " GROUP BY m.id ORDER BY cards DESC",
        (cut,),
    )
    return [
        {"id": r["id"], "name": r["name"], "days": _days(r["since"], at), "cards": r["cards"]}
        for r in rows
    ]


async def is_held(db: Database, team_id: str, at: datetime | None = None) -> bool:
    at = at or datetime.now(UTC)
    row = await db.fetchone(
        "SELECT 1 FROM teams WHERE id=? AND status IN ('stopped','archived') AND COALESCE(status_at, updated_at) < ?",
        (team_id, _iso(at - timedelta(seconds=HELD_AFTER_S))),
    )
    return row is not None


# for a query on tasks t that lists OPEN cards across teams: bind held_cut(). An archived team's are off the board at once
HELD_SQL = "t.team_id NOT IN (SELECT id FROM teams WHERE status='archived' OR (status='stopped' AND COALESCE(status_at, updated_at) < ?))"


def held_cut(at: datetime | None = None) -> str:
    return _iso((at or datetime.now(UTC)) - timedelta(seconds=HELD_AFTER_S))


def done_cut(at: datetime | None = None) -> str:
    """Finished cards last changed before this are off the boards and lists."""
    return _iso((at or datetime.now(UTC)) - timedelta(days=DONE_DAYS))


async def line(db: Database, at: datetime | None = None) -> str:
    """The one line for Ayman ("" when nothing is held)."""
    held = await held_teams(db, at)
    if not held:
        return ""
    parts = ", ".join(f"{h['name']} ({h['cards']} cards, stopped {h['days']} d)" for h in held[:5])
    return f"Stopped teams, their cards are held off the board: {parts}. They come back when the team runs."


async def junk(db: Database, at: datetime | None = None) -> list[dict[str, Any]]:
    """Open cards that belong to nobody for JUNK_S: no team at all, or a team that no longer exists (a scratch team that was torn
    down). [{id, since, why}]. A card of a team that exists (stopped or not) is never here: the hold above is for those."""
    at = at or datetime.now(UTC)
    rows = await db.fetchall(
        "SELECT t.message_id AS id, t.updated_at AS since,"
        " CASE WHEN t.team_id IS NULL THEN 'no team' ELSE 'its team no longer exists' END AS why"
        f" FROM tasks t WHERE t.state IN {OPEN} AND t.updated_at < ?"
        " AND (t.team_id IS NULL OR NOT EXISTS (SELECT 1 FROM teams x WHERE x.id=t.team_id)) ORDER BY t.updated_at",
        (_iso(at - timedelta(seconds=JUNK_S)),),
    )
    return [dict(r) for r in rows]


async def backfill_titles(db: Database) -> int:
    """Cards whose message carries a title but whose tasks.title is empty (tasks posted outside a team never had the column set):
    the board shows the title the sender wrote. Idempotent; returns how many rows were filled."""
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE tasks SET title=(SELECT SUBSTR(TRIM(json_extract(m.data, '$.task.title')), 1, 200) FROM messages m WHERE m.id=tasks.message_id)"
            " WHERE (title IS NULL OR TRIM(title)='') AND EXISTS (SELECT 1 FROM messages m WHERE m.id=tasks.message_id"
            " AND TRIM(COALESCE(json_extract(m.data, '$.task.title'), ''))<>'')"
        )
        return cur.rowcount


async def archive_junk(db: Database, at: datetime | None = None) -> list[str]:
    """Archive them (canceled, noted, audited; never deleted). Returns their ids. Idempotent."""
    out = []
    for j in await junk(db, at):
        note = f"archived: {j['why']}, untouched for over a week: it belonged to nobody (canceled, not deleted)"
        async with db.write() as c:
            cur = await c.execute(
                "UPDATE tasks SET state='canceled', updated_at=? WHERE message_id=? AND state IN "
                + OPEN,
                (now(), j["id"]),
            )
            if cur.rowcount != 1:
                continue
            await audit(
                c,
                "system",
                "task.stage",
                j["id"],
                {"to": "canceled", "note": note, "by": "archive"},
            )
            await dtasks._record_update(c, j["id"], "system", "canceled", note, None)  # noqa: SLF001
        out.append(j["id"])
    return out
