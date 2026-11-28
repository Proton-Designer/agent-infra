"""Who a task_update is PUSHED to, and how little of it is repeated (Ayman: cheaper notices).

A task_update is a room message, so everyone there can read it. It is rung, pushed or put in front of a turn only for the task's
assignee and its poster, plus the lead of the task's team when it needs a lead (review, blocked = input_required, failed: most team
cards are posted by the engineer who holds them), never for whoever made it (every caller already leaves a sender out), and for
nobody at all when it is the hub's own routine pipeline move (a commit reached main, a deploy completed the card)."""

from __future__ import annotations

from typing import Any

from hub.db.conn import Database

_ROUTINE = (
    "(m.sender_id='system' AND (COALESCE(json_extract(m.data,'$.state'),'')='completed'"
    " OR COALESCE(json_extract(m.data,'$.note'),'') LIKE 'merged %'))"
)


_FOR_LEAD = "COALESCE(json_extract(m.data,'$.state'),'') IN ('review','input_required','failed')"


def rings_sql(me: str) -> str:
    """SQL, true when message `m` may reach agent `me` (a column or a bound parameter) by itself. Anything but a task_update may."""
    return (
        f"(m.kind != 'task_update' OR (NOT {_ROUTINE} AND (EXISTS (SELECT 1 FROM tasks nt JOIN messages nr"
        f" ON nr.id=nt.message_id WHERE nt.message_id=json_extract(m.data,'$.task')"
        f" AND (nt.assignee_id={me} OR nr.sender_id={me}))"
        f" OR ({_FOR_LEAD} AND EXISTS (SELECT 1 FROM tasks lt JOIN teams tm ON tm.id=lt.team_id"
        f" WHERE lt.message_id=json_extract(m.data,'$.task') AND tm.lead_agent_id={me})))))"
    )


async def audience(db: Database, seq: int) -> set[str]:
    """The room members message `seq` may be pushed to (its sender never)."""
    rows = await db.fetchall(
        "SELECT mem.agent_id FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id != m.sender_id"
        f" WHERE m.seq=? AND {rings_sql('mem.agent_id')}",  # noqa: S608 (fixed text)
        (seq,),
    )
    return {r["agent_id"] for r in rows}


async def rings(db: Database, seq: int, agent_id: str) -> bool:
    """May message `seq` be pushed to this one agent (whose membership the caller has already checked)?"""
    row = await db.fetchone(
        f"SELECT 1 FROM messages m WHERE m.seq=:seq AND {rings_sql(':me')}",  # noqa: S608 (fixed text)
        {"seq": seq, "me": agent_id},
    )
    return row is not None


def slim_data(kind: str, body: str, thread_root: str | None, data: Any) -> Any:
    """What a task_update's `data` adds to its body and thread: a result_ref, or a task id that is not the thread. The state and
    note are the body ("task <state>: <note>"), so they are not sent twice. Anything unexpected is left exactly as it is."""
    if kind != "task_update" or not isinstance(data, dict):
        return data
    if set(data) - {"task", "state", "note", "result_ref"}:
        return data
    note = data.get("note")
    if body != f"task {data.get('state')}" + (f": {note}" if note else ""):
        return data
    out = {}
    if data.get("task") != thread_root:
        out["task"] = data.get("task")
    if data.get("result_ref"):
        out["result_ref"] = data["result_ref"]
    return out or None
