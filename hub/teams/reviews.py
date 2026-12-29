"""PIPELINE-TRUTH phase C: the review is on the work card, not a card of its own.

move_task(review, reviewer=...) asks; `hub-card verdict` (or update_task's `verdict`) answers. Only the named reviewer or the
owner answers, never the assignee. A verdict is about one commit (card_reviews row card+sha; the row with sha '' is the card's
current state): APPROVE of a commit that is no longer the card's tip approves nothing newer. CHANGES sends the card back to In progress (also when the work is already on main: it stays open), or to the backlog when nobody holds it any more, and its lead is told. A card with a
reviewer is completed by git only after APPROVE (hub/rules/hygiene.py).

A verdict on a card that is finished by then is recorded and moves nothing; CHANGES is told to the team's lead (hub.teams.late). Nobody
is asked to review a finished card."""

from __future__ import annotations

import re
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks
from hub.delivery.reminders import FINISHED
from hub.gates import evidence
from hub.gates import service as gates
from hub.limits import get_limits
from hub.messages import system_posts
from hub.rooms.errors import HubError
from hub.rules import hygiene
from hub.teams import approval, late, truth
from hub.teams import common as cm

VERDICTS = ("APPROVE", "CHANGES")
SAID_MAX = 4000  # the reviewer's 2000 and the recorded `ran:` lines put in front: neither pushes the other out
SHA = re.compile(r"[0-9a-f]{7,40}")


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
            "SELECT 1 FROM card_reviews WHERE task_id=? AND sha='' AND reviewer_id=? AND verdict IS NULL AND requested_at != ''",
            (task_id, reviewer),
        )
        is not None
    )


async def waiting_on(db: Database, task_id: str) -> str | None:
    """The named reviewer whose verdict is still waited for."""
    r = await db.fetchone(
        "SELECT reviewer_id FROM card_reviews WHERE task_id=? AND sha='' AND verdict IS NULL",
        (task_id,),
    )
    return r["reviewer_id"] if r else None


async def request(db: Database, actor: str, task_id: str, reviewer: str) -> None:
    async with db.write() as c:
        async with c.execute("SELECT state FROM tasks WHERE message_id=?", (task_id,)) as cur:
            row = await cur.fetchone()
        if row is not None and row["state"] in FINISHED:
            raise HubError(409, f"the card is {row['state']}: there is nothing to review on it")
        await c.execute(
            "INSERT INTO card_reviews(task_id, reviewer_id, requested_at) VALUES (?,?,?)"
            " ON CONFLICT(task_id, sha) DO UPDATE SET reviewer_id=excluded.reviewer_id, requested_at=excluded.requested_at,"
            " verdict=NULL, verdict_by=NULL, verdict_at=NULL",
            (task_id, reviewer, now()),
        )
        await audit(c, actor, "task.review.request", task_id, {"reviewer": reviewer})


def ask_line(task_id: str, title: str) -> str:
    return (
        f"Review card {task_id}: {title}\nVerdict on that card: `hub-card verdict {task_id} APPROVE|CHANGES <review-file>` "
        "(the file names the commit as @sha and what you re-ran). No review card of your own."
    ) + (f" In the note, {evidence.RAN_HOW}." if gates.ON else "")


async def waiting(db: Database, agent_id: str) -> list[Any]:
    """Cards in review that wait for this agent's verdict (the session-start brief)."""
    return await db.fetchall(
        "SELECT r.task_id AS id, COALESCE(t.title, '') AS title FROM card_reviews r JOIN tasks t ON t.message_id=r.task_id"
        " LEFT JOIN teams g ON g.id=t.team_id WHERE r.sha='' AND r.reviewer_id=? AND r.verdict IS NULL AND t.state='review'"
        " AND COALESCE(g.status, '') != 'archived'"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) ORDER BY r.requested_at LIMIT 5",
        (agent_id,),
    )


async def _judged(db: Database, task_id: str, given: str, note: str) -> tuple[str, str]:
    """(the commit this verdict is about, the card's tip). The commit: as given, else the note's first `@sha`, else the tip.
    Written in full when a bound commit of the card starts with it."""
    given = given.strip().lower()
    if given and not SHA.fullmatch(given):
        raise HubError(422, "sha: 7 to 40 hex characters")
    tip = await approval.current_tip(db, task_id)
    said = given or next(iter(hygiene.shas_in(note)), "") or tip
    full = await db.fetchone(
        "SELECT sha FROM card_commits WHERE task_id=? AND instr(sha, ?) = 1 LIMIT 1",
        (task_id, said),
    )
    return (full["sha"] if said and full else said), tip


async def verdict(
    db: Database,
    state: Any,
    ctx: AuthContext,
    task_id: str,
    value: str,
    note: str | None,
    sha: str = "",
) -> dict[str, Any]:
    from hub.teams import pipeline

    row = await db.fetchone(
        "SELECT reviewer_id FROM card_reviews WHERE task_id=? AND sha=''", (task_id,)
    )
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
    if not (cm.is_owner(ctx) or (row is not None and row["reviewer_id"] == ctx.agent_id)):
        raise HubError(
            403,
            "only the card's named reviewer or the owner gives a verdict (the assignee names one: "
            "move_task(review, reviewer=...))",
        )
    await get_limits(state).guard_paused(db, ctx)
    warning = ""
    own = note  # what the reviewer wrote: the commit judged is read from it, never from a recorded command's words
    if not cm.is_owner(ctx):  # EVIDENCE-GATES P5: refused before anything is written
        note = await evidence.fill(db, ctx.agent_id, task_id, note)
        warning = await evidence.on_verdict(db, state.notifier, ctx.agent_id, task_id, note)
    judged, tip = await _judged(db, task_id, sha or "", own)
    stale = bool(tip) and not tip.startswith(judged)  # APPROVE of an older commit covers it only
    current = value == "CHANGES" or not stale  # does it change the card's own state?
    ts = now()
    new = "working" if value == "CHANGES" else "review"
    said = f"{value}: {note}"[:SAID_MAX]
    posted, told, moved, to, his = None, None, False, "", ""
    async with db.write() as c:
        # the state as it is now: the card may have been finished while the verdict was being checked
        async with c.execute(
            "SELECT t.state, t.assignee_id, EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) AS waits"
            " FROM tasks t WHERE t.message_id=?",
            (task_id,),
        ) as cur:
            card = await cur.fetchone()
        assert card is not None  # it was just read, and a card is never deleted
        before = card["state"]
        finished = before in FINISHED
        holder = card["assignee_id"]  # who has it now: gone since it was handed in = nobody
        if new == "working" and not holder and not finished:
            new = "submitted"
            said = f"{said}\n(nobody holds this card any more: back to the backlog)"
        if not finished:
            if card["waits"] and before in ("review", "working"):
                raise HubError(
                    409, "the card is blocked: unblock it first, then the verdict can be given"
                )
            if before not in ("review", "working"):
                raise HubError(
                    409,
                    f"the card is in {pipeline.stage_of(before, False)}, with nothing handed in: a verdict needs work in progress or in review",
                )
            if before == "working" and new == "review" and not current:
                new = before  # APPROVE of an older commit than the tip: the work after it was not handed in, the card stays in progress
            # CARD-TRUTH B4: a verdict on a card in progress puts it in review (APPROVE) itself
            moved = before != new
            if moved and new == "review":
                said = f"{said}\n(moved to review by this verdict)"[:SAID_MAX]
            await c.execute(
                "UPDATE tasks SET state=?, updated_at=? WHERE message_id=?", (new, ts, task_id)
            )
        named = row["reviewer_id"] if row is not None else ctx.agent_id
        # '' = the card's current state; the commit's own row is what was said about it, kept
        for key in ([""] if current else []) + ([judged] if judged else []):
            await c.execute(
                "INSERT INTO card_reviews(task_id, sha, reviewer_id, requested_at, verdict, verdict_by, verdict_at)"
                " VALUES (?,?,?,?,?,?,?) ON CONFLICT(task_id, sha) DO UPDATE SET verdict=excluded.verdict,"
                " verdict_by=excluded.verdict_by, verdict_at=excluded.verdict_at",
                (task_id, key, named, ts, value, ctx.agent_id, ts),
            )
        await audit(
            c, ctx.agent_id, "task.review.verdict", task_id, {"verdict": value, "sha": judged}
        )
        if finished:
            await late.keep_in(c, ctx.agent_id, task_id, before, said)
            if value == "CHANGES" and cm.is_owner(ctx):
                his = late.his_words(task_id, before, judged, own)
                to = await late.reader(c, task_id, ctx.agent_id)
                if to and await late.told(c, task_id, ctx.agent_id, to, his):
                    to = ""
            elif value == "CHANGES":
                told = await late.changes(c, task_id, before, ctx.agent_id, judged, own)
        else:
            if moved:
                detail = {"from": before, "to": new, "note": said}
                await audit(c, ctx.agent_id, "task.stage", task_id, detail)
            posted = await dtasks._record_update(c, task_id, ctx.agent_id, new, said, None)  # noqa: SLF001
    if posted is None:
        if to and not await pipeline._dm(db, state, ctx, to, his, {"kind": "late_changes", "card": task_id}):  # noqa: SLF001  # fmt: skip
            async with (
                db.write() as c
            ):  # it could not go as his message: not lost, the hub quotes him
                told = await late.changes(c, task_id, before, ctx.agent_id, judged, own)
        elif to:
            told = (to, "", 0)
        return await _late(state, task_id, value, before, judged, stale, tip, told, warning)
    await dtasks._announce(db, state.notifier, ctx.agent_id, posted)  # noqa: SLF001
    lead = team["lead_agent_id"]
    if to := holder or (lead if value == "CHANGES" and lead != ctx.agent_id else None):
        await pipeline._dm(  # noqa: SLF001
            db, state, ctx, to, f"{said}\n(task {task_id})",
            {"kind": "task_verdict", "task_id": task_id, "verdict": value, "team_id": team["id"]},
        )  # fmt: skip
    if value == "CHANGES":
        await cm.emit(
            state, db, "task.stage",
            {"task_id": task_id, "team_id": team["id"], "stage": pipeline.stage_of(new, False), "from_stage": "review",
             "assignee_id": holder},
            team["id"],
        )  # fmt: skip
    out = {"message_id": task_id, "verdict": value, "state": new, "sha": judged}
    if stale:
        warning = f"{warning} {_older(tip, judged)}".strip()
    if new == "submitted":
        warning = f"{warning} Nobody holds this card any more: it is in the backlog, and needs somebody to make the changes.".strip()
    return {**out, "warning": warning} if warning else out


def _older(tip: str, judged: str) -> str:
    return f"the card's tip is now {tip[:12]}: this verdict is about {judged[:12]} only"


async def _late(
    state: Any,
    task_id: str,
    value: str,
    before: str,
    judged: str,
    stale: bool,
    tip: str,
    told: tuple[str, str, int] | None,
    warning: str,
) -> dict[str, Any]:
    """The answer to a verdict on a finished card."""
    parts = [warning, f"the card is already {before}: the verdict is recorded, the card is not moved"]  # fmt: skip
    if told:
        if told[1]:
            await system_posts.published(getattr(state, "notifier", None), *told[1:], told[0])
        parts.append(f"{told[0]} was told what you ask for")
    elif value == "CHANGES":
        parts.append(late.HOW.format(card=task_id))
    if stale:
        parts.append(_older(tip, judged))
    return {
        "message_id": task_id, "verdict": value, "state": before, "sha": judged,
        "warning": ". ".join(p for p in parts if p),
    }  # fmt: skip
