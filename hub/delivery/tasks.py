"""Tasks: atomic claim and A2A-style state machine (docs/20 §3, §7)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db, require_scope
from hub.db.conn import Database
from hub.db.util import now

router = APIRouter(prefix="/v1/tasks", tags=["tasks"])

# from-state -> allowed to-states. `submitted -> working` happens only through claim.
TRANSITIONS: dict[str, frozenset[str]] = {
    "submitted": frozenset({"canceled"}),
    "working": frozenset({"input_required", "completed", "failed", "canceled"}),
    "input_required": frozenset({"working", "failed", "canceled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "canceled": frozenset(),
}
STATES = tuple(TRANSITIONS)


class UpdateBody(BaseModel):
    state: str
    note: str | None = Field(default=None, max_length=2000)
    result_ref: str | None = Field(default=None, max_length=1000)


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


@router.post("/{message_id}/claim")
async def claim(
    message_id: str,
    ctx: AuthContext = Depends(require_scope("hub:tasks")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Atomic: exactly one claimer wins; everyone else gets 409."""
    ts = now()
    async with db.write() as c:
        async with c.execute(
            "SELECT t.state, t.assignee_id FROM tasks t JOIN messages m ON m.id = t.message_id"
            " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ?"
            " WHERE t.message_id = ?",
            (ctx.agent_id, message_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:  # unknown task, or caller is not in the task's room
            raise _err(404, "not_found", "no such task")
        won = await c.execute(
            "UPDATE tasks SET state='working', assignee_id=?, claimed_at=?, updated_at=?"
            " WHERE message_id=? AND state='submitted' AND assignee_id IS NULL",
            (ctx.agent_id, ts, ts, message_id),
        )
        if won.rowcount != 1:
            raise _err(409, "already_claimed", f"task is {row['state']}")
        await audit(c, ctx.agent_id, "task.claim", message_id)
    return {"message_id": message_id, "state": "working", "assignee_id": ctx.agent_id}


@router.put("/{message_id}")
async def update(
    message_id: str,
    body: UpdateBody,
    ctx: AuthContext = Depends(require_scope("hub:tasks")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """Assignee moves the task along; the poster may cancel; admins may do either."""
    if body.state not in STATES:
        raise _err(422, "invalid_state", f"state must be one of {list(STATES)}")
    ts = now()
    async with db.write() as c:
        async with c.execute(
            "SELECT t.state, t.assignee_id, m.sender_id FROM tasks t"
            " JOIN messages m ON m.id = t.message_id"
            " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ?"
            " WHERE t.message_id = ?",
            (ctx.agent_id, message_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise _err(404, "not_found", "no such task")
        is_admin = "admin" in ctx.scopes
        is_assignee = row["assignee_id"] == ctx.agent_id
        is_poster_cancel = row["sender_id"] == ctx.agent_id and body.state == "canceled"
        if not (is_admin or is_assignee or is_poster_cancel):
            raise _err(403, "forbidden", "only the assignee (or the poster, to cancel) may update")
        if body.state not in TRANSITIONS[row["state"]]:
            raise _err(409, "bad_transition", f"cannot go from {row['state']} to {body.state}")
        res = await c.execute(
            "UPDATE tasks SET state=?, updated_at=?, result_ref=COALESCE(?, result_ref)"
            " WHERE message_id=? AND state=?",
            (body.state, ts, body.result_ref, message_id, row["state"]),
        )
        if res.rowcount != 1:  # state moved under us
            raise _err(409, "bad_transition", "task state changed; retry")
        await audit(
            c,
            ctx.agent_id,
            "task.update",
            message_id,
            {"from": row["state"], "to": body.state, "note": body.note},
        )
    return {"message_id": message_id, "state": body.state}
