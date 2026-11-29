"""PIPELINE-TRUTH phase C: the review is on the work card, not a card of its own.

move_task(review, reviewer=...) asks; update_task(card, verdict=APPROVE|CHANGES, note=...) answers. The reviewer is never the
assignee. CHANGES sends the card back to In progress (also when the work is already on main: it stays open). A card with a
reviewer is completed by git only after APPROVE (hub/rules/hygiene.py)."""

from __future__ import annotations

from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks
from hub.gates import evidence
from hub.gates import service as gates
from hub.limits import get_limits
from hub.rooms.errors import HubError
from hub.teams import common as cm
from hub.teams import truth

VERDICTS = ("APPROVE", "CHANGES")


def on() -> None:
    if not truth.ON:
        raise HubError(404, "reviews on the card are off (HUB_PIPELINE_TRUTH)")


async def check_reviewer(db: Database, team_id: str, assignee: str | None, reviewer: str) -> None:
    on()
    if reviewer == assignee:
        raise HubError(422, "the assignee cannot review their own card")
    if not await cm.member_of(db, team_id, reviewer):
        raise HubError(422, "the reviewer must be an active member of the card's team")


async def pending(db: Database, task_id: str, reviewer: str) -> bool:
    """This reviewer has already been asked and has not answered (an APPROVE that new work cleared was answered: ask again)."""
    return (
        await db.fetchone(
            "SELECT 1 FROM card_reviews WHERE task_id=? AND reviewer_id=? AND verdict IS NULL AND requested_at != ''",
            (task_id, reviewer),
        )
        is not None
    )


async def request(db: Database, actor: str, task_id: str, reviewer: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,?)"
            " ON CONFLICT(task_id) DO UPDATE SET reviewer_id=excluded.reviewer_id, requested_at=excluded.requested_at,"
            " verdict=NULL, verdict_by=NULL, verdict_at=NULL",
            (task_id, reviewer, now()),
        )
        await audit(c, actor, "task.review.request", task_id, {"reviewer": reviewer})


def ask_line(task_id: str, title: str) -> str:
    return (
        f"Review card {task_id}: {title}\nVerdict on that card: update_task(message_id, verdict=APPROVE|CHANGES, "
        "note=what you re-ran). No review card of your own."
    ) + (f" In the note, {evidence.RAN_HOW}." if gates.ON else "")


async def waiting(db: Database, agent_id: str) -> list[Any]:
    """Cards in review that wait for this agent's verdict (the session-start brief)."""
    return await db.fetchall(
        "SELECT r.task_id AS id, COALESCE(t.title, '') AS title FROM card_reviews r JOIN tasks t ON t.message_id=r.task_id"
        " WHERE r.reviewer_id=? AND r.verdict IS NULL AND t.state='review' ORDER BY r.requested_at LIMIT 5",
        (agent_id,),
    )


async def verdict(
    db: Database, state: Any, ctx: AuthContext, task_id: str, value: str, note: str | None
) -> dict[str, Any]:
    from hub.teams import pipeline

    row = await db.fetchone("SELECT reviewer_id FROM card_reviews WHERE task_id=?", (task_id,))
    if row is None:
        on()  # with the flag off, a card that was already asked for can still be answered: git holds it until then
    value = (value or "").strip().upper()
    if value not in VERDICTS:
        raise HubError(422, f"verdict one of {VERDICTS}")
    note = (note or "").strip()
    if not note or len(note) > 2000:
        raise HubError(422, "a verdict needs a note: what you re-ran (at most 2000 characters)")
    r, team = await pipeline._load(db, ctx, task_id)  # noqa: SLF001
    cm.need_tasks(ctx)
    if r["assignee_id"] == ctx.agent_id:
        raise HubError(403, "you cannot give the verdict on your own card")
    if not (
        (row is not None and row["reviewer_id"] == ctx.agent_id)
        or cm.sees_all(ctx)
        or await cm.is_lead(db, ctx, team)
    ):
        raise HubError(403, "only the card's reviewer, the team lead or the owner gives a verdict")
    await get_limits(state).guard_paused(db, ctx)
    warning = ""
    if not cm.is_owner(ctx):  # EVIDENCE-GATES P5: refused before anything is written
        warning = await evidence.on_verdict(db, state.notifier, ctx.agent_id, task_id, note)
    ts = now()
    new = "working" if value == "CHANGES" else "review"
    said = f"{value}: {note}"[:2000]
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE tasks SET state=?, updated_at=? WHERE message_id=? AND state='review' AND NOT EXISTS"
            " (SELECT 1 FROM task_blockers b WHERE b.task_id=message_id AND b.resolved_at IS NULL)",
            (new, ts, task_id),
        )
        if cur.rowcount != 1:
            raise HubError(409, "the card is not waiting in review (moved, blocked or finished)")
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at, verdict, verdict_by, verdict_at) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(task_id) DO UPDATE SET verdict=excluded.verdict, verdict_by=excluded.verdict_by,"
            " verdict_at=excluded.verdict_at",
            (task_id, ctx.agent_id, ts, value, ctx.agent_id, ts),
        )
        await audit(c, ctx.agent_id, "task.review.verdict", task_id, {"verdict": value})
        if new == "working":
            await audit(
                c, ctx.agent_id, "task.stage", task_id, {"from": "review", "to": new, "note": said}
            )
        posted = await dtasks._record_update(c, task_id, ctx.agent_id, new, said, None)  # noqa: SLF001
    await dtasks._announce(db, state.notifier, ctx.agent_id, posted)  # noqa: SLF001
    if r["assignee_id"]:
        await pipeline._dm(  # noqa: SLF001
            db, state, ctx, r["assignee_id"], f"{said}\n(task {task_id})",
            {"kind": "task_verdict", "task_id": task_id, "verdict": value, "team_id": team["id"]},
        )  # fmt: skip
    if new == "working":
        await cm.emit(
            state, db, "task.stage",
            {"task_id": task_id, "team_id": team["id"], "stage": "in_progress", "from_stage": "review",
             "assignee_id": r["assignee_id"]},
            team["id"],
        )  # fmt: skip
    out = {"message_id": task_id, "verdict": value, "state": new}
    return {**out, "warning": warning} if warning else out
