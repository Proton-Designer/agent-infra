"""Tasks: atomic claim and A2A-style state machine (docs/20 §3, §7)."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aiosqlite
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from hub.auth.audit import audit
from hub.auth.deps import AuthContext, get_db, require_scope
from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.delivery import notices
from hub.delivery.notify import Notifier
from hub.delivery.reminders import FINISHED
from hub.limits import Limits, get_limits

router = APIRouter(prefix="/v1/tasks", tags=["tasks"])
log = logging.getLogger("hub.tasks")

# from-state -> allowed to-states. `submitted -> working` happens only through claim.
TRANSITIONS: dict[str, frozenset[str]] = {
    "submitted": frozenset({"canceled"}),
    "working": frozenset({"input_required", "review", "completed", "failed", "canceled"}),
    "input_required": frozenset({"working", "failed", "canceled"}),
    "review": frozenset({"completed", "working", "failed", "canceled"}),  # TASK-150
    "completed": frozenset(),
    "failed": frozenset(),
    "canceled": frozenset(),
}
STATES = tuple(TRANSITIONS)


def hands_in(frm: str, to: str, holder: bool) -> bool:
    """Work that is done but was never taken up: the card's own holder may hand it in straight from the backlog. That claims it and puts
    it in review in one step; every gate and limit of a hand-in applies, and nothing else skips the claim."""
    return holder and (frm, to) == ("submitted", "review")


def instead(frm: str, to: str, blocked: bool = False) -> str:
    """What to do when a card cannot go from state `frm` to state `to`: a refusal that only says no is tried again."""
    if frm in FINISHED:
        from hub.teams import derive  # lazy: it writes updates through this module

        git = " (a new commit on its own branch reopens it by itself)" if derive.ON and frm == "completed" else ""  # fmt: skip
        return (
            f"a finished card stays finished, for everybody{git}: put what is left on a new card "
            "(add_pipeline_task, or ask the team's lead for one)"
        )
    if blocked:
        return "it waits for something: unblock it first (unblock_task), or, if it is not wanted any more, cancel it (canceled, with a note)"
    if frm == "submitted" and to == "review":
        return "only the agent it is assigned to hands it in from the backlog; if that is nobody yet, take it up first (in_progress, or claim_task)"
    if frm == "submitted":
        return "take it up first (in_progress, or claim_task); if the work is done, its holder can hand it in (review)"
    if frm == "input_required":
        return "it asked for input: take it up again first (in_progress, or update_task working)"
    return "look at its stage first"


class UpdateBody(BaseModel):
    state: str
    note: str | None = Field(default=None, max_length=2000)
    result_ref: str | None = Field(default=None, max_length=1000)


def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


async def _record_update(
    c: aiosqlite.Connection,
    message_id: str,
    actor: str,
    state: str,
    note: str | None,
    result_ref: str | None,
    assigned: bool = False,  # the card got its assignee with this update: it rings even though the state is progress
    extra: dict[str, Any]
    | None = None,  # `resumed`: back in review, not handed in again; `not_him`: nothing for Ayman's phone
) -> dict[str, Any]:
    """Post a `task_update` message into the task's room (same transaction as the state change)."""
    async with c.execute(
        "SELECT m.room_id, m.thread_root, r.retention_days, t.assignee_id FROM messages m"
        " JOIN rooms r ON r.id = m.room_id JOIN tasks t ON t.message_id = m.id WHERE m.id = ?",
        (message_id,),
    ) as cur:
        t = await cur.fetchone()
    assert t is not None
    body = f"task {state}" + (f": {note}" if note else "")
    data = {"task": message_id, "state": state, "note": note, "result_ref": result_ref}
    if assigned:
        data["assigned"] = True
    data |= extra or {}
    cur2 = await c.execute(
        "INSERT INTO messages(id, room_id, sender_id, kind, body, data, thread_root, created_at,"
        " expires_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            new_id(),
            t["room_id"],
            actor,
            "task_update",
            body,
            json.dumps(data),
            t["thread_root"] or message_id,
            now(),
            in_seconds(t["retention_days"] * 86400),
        ),
    )
    return {
        "room_id": t["room_id"],
        "seq": cur2.lastrowid,
        "event": {
            "message_id": message_id,
            "state": state,
            "assignee_id": t["assignee_id"],
            "room_id": t["room_id"],
            "seq": cur2.lastrowid,
        },
    }


async def _announce(db: Database, notifier: Notifier, actor: str, posted: dict[str, Any]) -> None:
    """After commit: wake long-polls/streams of the assignee and poster (nobody for a routine system move). The room can still
    read it; the dashboard and the wake dispatcher see every message through their taps and filter for themselves."""
    ids = sorted(await notices.audience(db, posted["seq"]) - {actor})
    try:
        await notifier.publish(posted["room_id"], posted["seq"], ids)
        await notifier.emit("task_update", posted["event"], ids)
    except Exception:  # the update is committed; never fail the request over a push
        log.exception("task_update notify failed")


async def _guard(db: Database, ctx: AuthContext, message_id: str, limits: Limits) -> None:
    """Task changes post messages, so they obey the global pause and the send budget."""
    await limits.guard_paused(db, ctx)
    row = await db.fetchone(
        "SELECT m.room_id FROM tasks t JOIN messages m ON m.id = t.message_id"
        " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ? WHERE t.message_id = ?",
        (ctx.agent_id, message_id),
    )
    if row is None:
        raise _err(404, "not_found", "no such task")
    await limits.check_send(db, ctx, row["room_id"])


async def claim_task(
    db: Database, ctx: AuthContext, message_id: str, limits: Limits, notifier: Notifier
) -> dict[str, Any]:
    """Atomic: exactly one claimer wins; everyone else gets 409. Obeys pause and send budget."""
    await _guard(db, ctx, message_id, limits)
    from hub.teams import derive, late, reviews  # lazy: they write updates through this module

    await late.keep(db, ctx.agent_id, message_id, "asked after it was finished: claim it")
    if why := await derive.parent_refusal(db, message_id, "working"):
        raise _err(409, "follows_children", why)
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
        await reviews.not_by_a_reviewer(db, ctx, message_id, ctx.agent_id)
        won = await c.execute(
            "UPDATE tasks SET state='working', assignee_id=?, claimed_at=?, updated_at=?"
            " WHERE message_id=? AND state='submitted' AND (assignee_id IS NULL OR assignee_id=?)",
            (
                ctx.agent_id,
                ts,
                ts,
                message_id,
                ctx.agent_id,
            ),  # a pre-assigned task: its assignee only
        )
        if won.rowcount != 1:
            raise _err(409, "already_claimed", f"task is {row['state']}")
        await audit(c, ctx.agent_id, "task.claim", message_id)
        posted = await _record_update(
            c, message_id, ctx.agent_id, "working", None, None, assigned=row["assignee_id"] is None
        )
    await _announce(db, notifier, ctx.agent_id, posted)
    await derive.rollup(db, None, message_id)
    out = {"message_id": message_id, "state": "working", "assignee_id": ctx.agent_id}
    from hub.teams import ledger  # lazy: the team rules read the delivery modules

    if pointer := await ledger.for_task(db, message_id):
        out["ledger"] = pointer  # TASK-243
    return out


async def release(c: Any, agent_id: str, ts: str, team_id: str | None = None) -> None:
    """The open cards of an agent that is gone (revoked, expired, or out of its team: `team_id`) are nobody's. Work in progress goes back
    to the backlog; a blocked card and one in review keep their stage, and the lead is told (hub.teams.forgotten)."""
    await c.execute(
        "UPDATE tasks SET state=CASE WHEN state='working' OR (state='input_required' AND NOT EXISTS (SELECT 1 FROM"
        " task_blockers b WHERE b.task_id=tasks.message_id AND b.resolved_at IS NULL)) THEN 'submitted' ELSE state END,"
        " assignee_id=NULL, claimed_at=NULL, updated_at=? WHERE assignee_id=? AND (? IS NULL OR team_id=?)"
        " AND state IN ('submitted','working','input_required','review')",
        (ts, agent_id, team_id, team_id),
    )


# a precondition a caller adds to a task write: runs on the open transaction's connection, raises to refuse
Check = Callable[[Any], Awaitable[None]]

# a task in one of these can take a progress note without changing state
NOTABLE = ("working", "input_required", "review")


async def record_progress(
    c: aiosqlite.Connection,
    message_id: str,
    actor: str,
    state: str,
    note: str,
    ts: str,
    result_ref: str | None = None,
) -> None:
    """A progress note on an open task: kept on the card and it counts as news for the staleness clock. Nothing changes state,
    so no task_update is posted and nobody is rung."""
    res = await c.execute(
        "UPDATE tasks SET updated_at=?, result_ref=COALESCE(?, result_ref) WHERE message_id=? AND state=?",
        (ts, result_ref, message_id, state),
    )
    if res.rowcount != 1:
        raise _err(409, "bad_transition", "task state changed; retry")
    await audit(c, actor, "task.note", message_id, {"state": state, "note": note})


async def update_task(
    db: Database,
    ctx: AuthContext,
    message_id: str,
    state: str,
    note: str | None,
    result_ref: str | None,
    limits: Limits,
    notifier: Notifier,
    *,
    check: Check | None = None,
) -> dict[str, Any]:
    """`_update`, which commits what it kept of an update that came too late; the refusal follows."""
    out = await _update(db, ctx, message_id, state, note, result_ref, limits, notifier, check=check)
    if why := out.pop("too_late", None):
        raise _err(409, "bad_transition", why)
    return out


async def _update(
    db: Database,
    ctx: AuthContext,
    message_id: str,
    state: str,
    note: str | None,
    result_ref: str | None,
    limits: Limits,
    notifier: Notifier,
    *,
    check: Check | None = None,
) -> dict[str, Any]:
    """Assignee moves the task along; the poster may cancel, and so may the lead of the card's team (saying why); admins may do either. `check` runs first inside the write
    transaction and raises to refuse (a precondition nothing can slip past)."""
    if state not in STATES:
        raise _err(422, "invalid_state", f"state must be one of {list(STATES)}")
    await _guard(db, ctx, message_id, limits)
    from hub.teams import derive  # lazy: it writes updates through this module

    held = await db.fetchone("SELECT state FROM tasks WHERE message_id=?", (message_id,))
    if (
        held
        and held["state"] != state
        and (why := await derive.parent_refusal(db, message_id, state))
    ):
        raise _err(409, "follows_children", why)
    if (
        state == "completed" and ctx.tier != "owner"
    ):  # EVIDENCE-GATES P2: a team card needs evidence
        if await db.fetchone(
            "SELECT 1 FROM tasks WHERE message_id=? AND assignee_id=? AND team_id IS NOT NULL AND state != 'completed'",
            (message_id, ctx.agent_id),
        ):
            from hub.gates import evidence  # lazy, as below
            from hub.teams import reviews

            await reviews.not_before_both(db, ctx, message_id)
            await evidence.on_complete(db, notifier, ctx.agent_id, message_id)
    if note and state in ("review", "completed"):  # EVIDENCE-GATES P4: the assignee's hand-in note
        mine = await db.fetchone(
            "SELECT 1 FROM tasks WHERE message_id=? AND assignee_id=?", (message_id, ctx.agent_id)
        )
        if mine:
            from hub.gates import admissions  # lazy: the gates post through the message service

            await admissions.on_note(db, notifier, ctx.agent_id, message_id, note)
    ts = now()
    async with db.write() as c:
        if check:
            await check(c)
        async with c.execute(
            "SELECT t.state, t.assignee_id, m.sender_id, EXISTS (SELECT 1 FROM teams x JOIN team_members tm ON tm.team_id=x.id"
            " AND tm.agent_id=x.lead_agent_id AND tm.removed_at IS NULL WHERE x.id=t.team_id AND x.lead_agent_id=?) AS leads"
            " FROM tasks t JOIN messages m ON m.id = t.message_id"
            " JOIN members mem ON mem.room_id = m.room_id AND mem.agent_id = ?"
            " WHERE t.message_id = ?",
            (ctx.agent_id, ctx.agent_id, message_id),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise _err(404, "not_found", "no such task")
        is_admin = "admin" in ctx.scopes
        is_assignee = row["assignee_id"] == ctx.agent_id
        is_poster_cancel = row["sender_id"] == ctx.agent_id and state == "canceled"
        is_lead_cancel = bool(row["leads"]) and state == "canceled"
        if not (is_admin or is_assignee or is_poster_cancel or is_lead_cancel):
            raise _err(
                403,
                "forbidden",
                "only the assignee may update (the poster or the team's lead may cancel)",
            )
        if (
            is_lead_cancel
            and not (is_admin or is_assignee or is_poster_cancel)
            and not (note or "").strip()
        ):
            raise _err(422, "note_required", "say why it is canceled (what replaced it)")
        if state == row["state"] and state in NOTABLE and (note or "").strip():
            await record_progress(c, message_id, ctx.agent_id, state, note or "", ts, result_ref)
            return {"message_id": message_id, "state": state, "noted": True}
        if row["state"] in FINISHED:  # kept on the card, moves nothing
            from hub.teams import late  # lazy: the team modules write updates through this one

            words = " ".join(x for x in ((note or "").strip(), (result_ref or "").strip()) if x)
            same = state == row["state"]
            if words or not same:
                said = words if same else f"asked after it was finished: update to {state}" + (f": {words}" if words else "")  # fmt: skip
                await late.keep_in(c, ctx.agent_id, message_id, row["state"], said)
            if same and words:
                return {"message_id": message_id, "state": state, "noted": True}
            return {
                "too_late": f"cannot go from {row['state']} to {state}: {instead(row['state'], state)}. {late.KEPT}"
            }
        async with c.execute(
            "SELECT on_kind FROM task_blockers WHERE task_id=? AND resolved_at IS NULL",
            (message_id,),
        ) as bcur:
            blocked = await bcur.fetchone()
        handed_in = hands_in(row["state"], state, is_assignee)
        if state not in TRANSITIONS[row["state"]] and not handed_in:
            raise _err(
                409,
                "bad_transition",
                f"cannot go from {row['state']} to {state}: {instead(row['state'], state, blocked is not None and row['state'] != 'submitted')}",
            )
        if blocked and state in ("review", "completed") and row["state"] != "submitted":
            raise _err(409, "blocked", "task has an open blocker; unblock it first")
        if blocked:  # leaving input_required (or ending) closes the blocker
            from hub.teams import blockers  # lazy, as `late` above

            if lead := await blockers.lead_decides(c, ctx, message_id):
                raise _err(409, "blocked", blockers.decided_by(lead))
            await c.execute(
                "UPDATE task_blockers SET resolved_at=?, resolved_by=? WHERE task_id=? AND resolved_at IS NULL",
                (ts, ctx.agent_id, message_id),
            )
        res = await c.execute(
            "UPDATE tasks SET state=?, updated_at=?, result_ref=COALESCE(?, result_ref),"
            " blocked_since=CASE WHEN ?='input_required' THEN blocked_since ELSE NULL END,"
            " claimed_at=CASE WHEN ? THEN ? ELSE claimed_at END WHERE message_id=? AND state=?",
            (state, ts, result_ref, state, handed_in, ts, message_id, row["state"]),
        )
        if res.rowcount != 1:  # state moved under us
            raise _err(409, "bad_transition", "task state changed; retry")
        await audit(
            c,
            ctx.agent_id,
            "task.update",
            message_id,
            {"from": row["state"], "to": state, "note": note}
            | ({"unblocked": blocked["on_kind"]} if blocked else {}),
        )
        posted = await _record_update(c, message_id, ctx.agent_id, state, note, result_ref)
    await _announce(db, notifier, ctx.agent_id, posted)
    await derive.rollup(db, None, message_id)  # a parent card follows its children
    return {"message_id": message_id, "state": state}


@router.post("/{message_id}/claim")
async def claim(
    message_id: str,
    request: Request,
    ctx: AuthContext = Depends(require_scope("hub:tasks")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    st = request.app.state
    return await claim_task(db, ctx, message_id, get_limits(st), st.notifier)


@router.put("/{message_id}")
async def update(
    message_id: str,
    body: UpdateBody,
    request: Request,
    ctx: AuthContext = Depends(require_scope("hub:tasks")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    st = request.app.state
    return await update_task(
        db, ctx, message_id, body.state, body.note, body.result_ref, get_limits(st), st.notifier
    )


@router.get("")
async def my_open_tasks(
    claimed_by: str | None = Query(default=None, description="only `me` is supported"),
    team: str | None = Query(default=None),
    stage: str | None = Query(default=None),
    assignee: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    include_complete: str = Query(
        default="recent", description="all: finished cards older than 7 days too"
    ),
    ctx: AuthContext = Depends(require_scope("hub:tasks")),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    """`claimed_by=me`: the caller's OWN claimed tasks still `working` / `input_required` / `review` (ids and states only, no
    task text), so a restarted worker can release what a crash left behind. `team`/`stage`/`assignee`: pipeline tasks the
    caller may see (docs/80-agent-teams-api.md §4)."""
    if claimed_by is None:
        if team is None and stage is None and assignee is None:
            raise _err(422, "invalid_filter", "claimed_by=me, or team/stage/assignee, is required")
        from hub.teams import pipeline

        return {
            "tasks": await pipeline.list_tasks(
                db,
                ctx,
                team=team,
                stage=stage,
                assignee=assignee,
                limit=limit,
                include_complete=include_complete,
            )
        }
    if claimed_by != "me":
        raise _err(422, "invalid_filter", "claimed_by must be `me`")
    rows = await db.fetchall(
        "SELECT message_id, state, claimed_at, updated_at FROM tasks"
        " WHERE assignee_id=? AND state IN ('working','input_required','review')"
        " ORDER BY claimed_at LIMIT 100",
        (ctx.agent_id,),
    )
    return {"tasks": [dict(r) for r in rows]}
