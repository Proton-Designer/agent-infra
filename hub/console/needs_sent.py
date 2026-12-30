"""When what a "Needs you" row shows reached Ayman (NEEDS-SENT-AT). Not the row's `since`, which sorts it and gives its age: that is
the oldest of everything an agent has open, and for a task the last change of any kind. Reads only."""

from __future__ import annotations

import hashlib
from typing import Any

from hub.db.conn import Database

# the first update that brought the task into the state it is in: later ones in the same state (a reassignment), and one that only
# puts it back in review, brought him nothing new
_TASK = (
    "SELECT MIN(m.created_at) AS at FROM messages m WHERE m.thread_root=:root AND m.kind='task_update'"
    " AND json_extract(m.data,'$.task')=:id AND json_extract(m.data,'$.state')=:state"
    " AND json_extract(m.data,'$.resumed') IS NULL AND m.seq > COALESCE((SELECT MAX(o.seq) FROM messages o WHERE o.thread_root=:root"
    " AND o.kind='task_update' AND json_extract(o.data,'$.task')=:id AND json_extract(o.data,'$.state')!=:state), 0)"
)
# the reasons of hub/teams/reports.waiting_on_ayman that have a time of their own; a directive row's key ends with its reason's hash
_REASONS = {
    "has a question waiting for an answer": "SELECT MIN(asked_at) AS at FROM goal_questions WHERE goal_id=? AND answered_at IS NULL",
    "has a report waiting for acceptance": "SELECT MIN(at) AS at FROM goal_reports WHERE goal_id=? AND decision IS NULL",
    "is past its due time": "SELECT overdue_reminded_at AS at FROM goals WHERE id=?",
}
_BY_HASH = {hashlib.sha256(why.encode()).hexdigest()[:8]: sql for why, sql in _REASONS.items()}
# any other: the delivery failed or was not acknowledged. When it last went out, else when the project was made
_DELIVERY = (
    "SELECT COALESCE((SELECT MAX(d.sent_at) FROM goal_deliveries d WHERE d.goal_id=g.id), g.created_at) AS at"
    " FROM goals g WHERE g.id=?"
)


async def of(db: Database, row: dict[str, Any]) -> str | None:
    """The stored time for one row of hub/console/needs_card."""
    if row["type"] == "task":
        if row["blocked"]:
            return row["since"]  # when the blocker that waits for him was made
        task = row["task_id"]
        t = await db.fetchone("SELECT thread_root FROM messages WHERE id=?", (task,))
        root = (t["thread_root"] if t else None) or task
        found = await db.fetchone(_TASK, {"root": root, "id": task, "state": row["state"]})
        return (found["at"] if found else None) or row["since"]  # its updates have expired
    if row["type"] == "directive":
        _, goal, why = (row["key"].split(":") + ["", ""])[:3]
        found = await db.fetchone(_BY_HASH.get(why, _DELIVERY), (goal,))
        return found["at"] if found else None
    return row.get("sent_at") or row["since"]
