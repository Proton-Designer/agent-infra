"""Who a task_update is PUSHED to, and how little of it is repeated (Ayman: cheaper notices).

A task_update is a room message, so everyone there can read it. It is rung, pushed or put in front of a turn only for the task's
assignee and its poster, plus the lead of the task's team when it needs a lead (review, blocked = input_required, failed: most team
cards are posted by the engineer who holds them), never for whoever made it (every caller already leaves a sender out), and for
nobody at all when it is the hub's own routine pipeline move (a commit reached main, a deploy completed the card) or mere progress
(state working or submitted with the assignee unchanged: NOTICE-NOISE), except that a note someone else puts on a card still reaches
its assignee."""

from __future__ import annotations

from typing import Any

from hub.db.conn import Database
from hub.delivery import reminders

VERDICT_ONCE = True  # HUB_VERDICT_ONCE: a verdict the hub also sent to me as a DM counts and rings once (the DM)


def configure(verdict_once: bool) -> None:
    global VERDICT_ONCE
    VERDICT_ONCE = verdict_once


_ROUTINE = (
    "(m.sender_id='system' AND (COALESCE(json_extract(m.data,'$.state'),'')='completed'"
    " OR COALESCE(json_extract(m.data,'$.note'),'') LIKE 'merged %'))"
)


_PROGRESS = (
    "(COALESCE(json_extract(m.data,'$.state'),'') IN ('working','submitted')"
    " AND COALESCE(json_extract(m.data,'$.assigned'),0)=0"  # someone took the card
    " AND COALESCE(json_extract(m.data,'$.note'),'') NOT LIKE 'reassigned from %')"
)

# a team card posted by its own assignee is bookkeeping: nobody is waiting for it (the lead hears it when it needs a lead)
_OWN_CARD = (
    "(m.kind='task' AND EXISTS (SELECT 1 FROM tasks oc WHERE oc.message_id=m.id"
    " AND oc.team_id IS NOT NULL AND oc.assignee_id=m.sender_id))"
)


def _said_to(me: str) -> str:
    """The one progress update that rings: words someone else put on MY card (Ayman's console answer, a card sent back with a
    note). My own note rings nobody, as the sender is never in an audience."""
    return (
        "(m.sender_id != 'system' AND COALESCE(json_extract(m.data,'$.note'),'') != ''"
        " AND EXISTS (SELECT 1 FROM tasks st WHERE st.message_id=json_extract(m.data,'$.task')"
        f" AND st.assignee_id={me}))"
    )


def _told_by_dm(me: str) -> str:
    """A block is one event: whoever the hub DID DM "Blocked: ... is blocked on you" (the agent named, or the lead of the team
    named) is not also pushed its task_update. Only the DM's existence counts: when it could not be sent (pause, budget), the update
    is what tells them."""
    return (
        "(COALESCE(json_extract(m.data,'$.state'),'')='input_required'"
        " AND COALESCE(json_extract(m.data,'$.note'),'') LIKE 'blocked on %'"
        " AND EXISTS (SELECT 1 FROM members bm JOIN rooms br ON br.id=bm.room_id AND br.kind='dm'"
        f" JOIN messages bd ON bd.room_id=br.id WHERE bm.agent_id={me} AND bd.seq > m.seq AND bd.sender_id=m.sender_id"
        " AND json_extract(bd.data,'$.kind')='task_blocked' AND json_extract(bd.data,'$.task_id')=json_extract(m.data,'$.task')))"
    )


def _verdict_by_dm(me: str) -> str:
    """A verdict is one event: whoever the card's line names as `told` AND was really sent the verdict by DM is not also counted or
    rung for the line. It stays in the inbox, in the normal read. Without the DM (pause, budget) the line is what tells them."""
    return (
        f"(COALESCE(json_extract(m.data,'$.told'),'')={me}"
        " AND EXISTS (SELECT 1 FROM members vm JOIN rooms vr ON vr.id=vm.room_id AND vr.kind='dm'"
        f" JOIN messages vd ON vd.room_id=vr.id WHERE vm.agent_id={me} AND vd.seq > m.seq AND vd.sender_id=m.sender_id"
        " AND json_extract(vd.data,'$.kind')='task_verdict' AND json_extract(vd.data,'$.task_id')=json_extract(m.data,'$.task')))"
    )


_FOR_LEAD = "COALESCE(json_extract(m.data,'$.state'),'') IN ('review','input_required','failed')"


def rings_sql(me: str, now: bool = True) -> str:
    """SQL, true when message `m` may reach agent `me` (a column or a bound parameter) by itself. A task_update, a self-posted
    team card and a reminder whose card needs nothing any more (hub.delivery.reminders) are filtered; anything else may.
    `now=False` leaves the last one out: for what was so when the message was handed over, whatever became of the card since."""
    current = f" AND NOT {reminders.OUT_OF_DATE}" if now else ""
    told = f" AND NOT {_told_by_dm(me)}" + (
        f" AND NOT {_verdict_by_dm(me)}" if VERDICT_ONCE else ""
    )
    return (  # one parenthesised condition: callers append it with AND
        f"(NOT {_OWN_CARD}{current} AND (m.kind != 'task_update' OR (NOT {_ROUTINE} AND (NOT {_PROGRESS} OR {_said_to(me)}) {told} AND (EXISTS (SELECT 1 FROM tasks nt JOIN messages nr"
        f" ON nr.id=nt.message_id WHERE nt.message_id=json_extract(m.data,'$.task')"
        f" AND (nt.assignee_id={me} OR nr.sender_id={me}))"
        f" OR ({_FOR_LEAD} AND EXISTS (SELECT 1 FROM tasks lt JOIN teams tm ON tm.id=lt.team_id"
        f" WHERE lt.message_id=json_extract(m.data,'$.task') AND tm.lead_agent_id={me}))))))"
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
    if set(data) - {"task", "state", "note", "result_ref", "assigned", "told"}:
        return data
    note = data.get("note")
    if body != f"task {data.get('state')}" + (f": {note}" if note else ""):
        return data
    out = {}
    if data.get("task") != thread_root:
        out["task"] = data.get("task")
    if data.get("result_ref"):
        out["result_ref"] = data["result_ref"]
    if data.get("told"):  # who has the same text as a direct message (admission.told_directly)
        out["told"] = data["told"]
    return out or None
