"""RM-6 step 2, part A: which unread message opens a sleeping member again. The first rule that fits one of them wins:

  0  somebody pressed Wake (no message needed)
  1  it is from Ayman
  2  it gives the member a task or a review (or sends a task back)
  3  it answers a question of the member's own
  4  it says a card of the member's is no longer blocked (also without a message: the block ended since it fell asleep)
  5  its sender said "now"
  6  it is a question that has waited an hour

Never: a task_update, a line of the hub's, a copy for information, a post in a room that does not name it. Everything else waits
until the member is next up. Only what is unread counts, so one wake reads it all in one go."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database
from hub.delivery import quota, received

QUESTION_AFTER = timedelta(hours=1)
OPEN = "('submitted','working','input_required','review')"


def _question(m: str) -> str:
    """Fixed SQL: the message `m` asks something."""
    return f"({m}.requires_ack=1 OR rtrim({m}.body, ' ' || char(10)) LIKE '%?')"


_UNREAD = (
    "SELECT m.seq, m.sender_id, m.kind, m.ring_now, m.created_at,"  # noqa: S608 (fixed text)
    " json_extract(m.data,'$.kind') AS said, json_extract(m.data,'$.verdict') AS verdict,"
    " EXISTS(SELECT 1 FROM tasks t WHERE t.message_id=json_extract(m.data,'$.task_id') AND t.assignee_id=:me) AS mine,"
    f" {_question('m')} AS asks,"
    # its answer: a reply in a thread where the member asked, or the next DM after a question of the member's
    " (EXISTS(SELECT 1 FROM messages q WHERE m.thread_root IS NOT NULL AND (q.id=m.thread_root OR q.thread_root=m.thread_root)"
    f" AND q.sender_id=:me AND q.seq < m.seq AND {_question('q')})"
    " OR (r.kind='dm' AND EXISTS(SELECT 1 FROM messages q WHERE q.seq=(SELECT MAX(p.seq) FROM messages p"
    f" WHERE p.room_id=m.room_id AND p.sender_id=:me AND p.seq < m.seq) AND {_question('q')}))) AS answers"
    " FROM members mem JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq JOIN rooms r ON r.id=m.room_id"
    " WHERE mem.agent_id=:me AND m.sender_id != :me AND m.created_at <= :at AND (m.expires_at IS NULL OR m.expires_at > :at)"
    f" AND {received.for_me_sql()} AND NOT {received.read_sql()} AND {quota.NOT_HELD_SQL}"
)

BUTTON, FROM_AYMAN, TASK, ANSWER, UNBLOCKED, NOW, WAITED = (
    "the Wake button",
    "a message from Ayman",
    "a task or review for it",
    "an answer to its question",
    "a card of its own is no longer blocked",
    "the sender said now",
    "a question has waited an hour",
)
ORDER = (BUTTON, FROM_AYMAN, TASK, ANSWER, UNBLOCKED, NOW, WAITED)  # the most important first


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def rule(m: Any, at: datetime) -> str | None:
    """The first rule this unread message fits at `at`; None: it waits."""
    if m["sender_id"] == "ayman":
        return FROM_AYMAN
    if m["sender_id"] == "system" or m["kind"] in ("task_update", "system"):
        return None
    said = m["said"]
    if (
        m["kind"] == "task"
        or said in ("task_review", "task_sent_back", "team_kickoff", "directive")
        or (said == "task_reassigned" and m["mine"])
        or (said == "task_verdict" and m["verdict"] == "CHANGES")
    ):
        return TASK
    if said == "answer" or m["answers"]:
        return ANSWER
    if said == "task_unblocked":
        return UNBLOCKED
    if m["ring_now"]:
        return NOW
    if m["asks"] and m["created_at"] <= _iso(at - QUESTION_AFTER):
        return WAITED
    return None


async def unread(db: Database, agent_id: str, at: datetime) -> list[Any]:
    return await db.fetchall(_UNREAD, {"me": agent_id, "at": _iso(at)})


async def why_wake(db: Database, agent_id: str, at: datetime) -> str | None:
    """Why this sleeping member was to be opened at `at`; None: let it sleep (or it is not asleep)."""
    me = await db.fetchone("SELECT since, asked_at FROM asleep WHERE agent_id=?", (agent_id,))
    if me is None:
        return None
    found = {rule(m, at) for m in await unread(db, agent_id, at)}
    freed = await db.fetchone(
        "SELECT 1 FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id"  # noqa: S608 (fixed text)
        f" WHERE t.assignee_id=? AND t.state IN {OPEN} AND b.resolved_at > ? AND b.resolved_at <= ? LIMIT 1",
        (agent_id, me["since"], _iso(at)),
    )
    if freed is not None:
        found.add(UNBLOCKED)
    if "" < me["asked_at"] <= _iso(at):
        found.add(BUTTON)
    return next((why for why in ORDER if why in found), None)


async def overdue(db: Database, agent_id: str, at: datetime, limit: timedelta) -> bool:
    """A reason to open it has stood for `limit`: it should be up by now, and is not."""
    return await why_wake(db, agent_id, at - limit) is not None


async def wakes(db: Database, agent_id: str, seq: int, at: datetime) -> bool:
    """Would message `seq` open this member as things stand (a question only after its hour)."""
    return any(m["seq"] == seq and rule(m, at) for m in await unread(db, agent_id, at))
