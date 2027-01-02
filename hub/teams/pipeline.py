# pyright: reportOptionalSubscript=false

"""Team pipeline: tasks with stages, review, blockers (docs/80-agent-teams-api.md §4–§5). Tasks stay messages of kind
`task` in the team room plus a `tasks` row; the task id is the message id."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.auth.tokens import in_seconds
from hub.console.text import oneline
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks
from hub.delivery.reminders import FINISHED
from hub.gates import admissions, directive_fields, evidence
from hub.limits import get_limits
from hub.messages import attachments as atts
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError
from hub.rooms.service import dm_room_id
from hub.teams import blockers, cardtruth, late, reviews, scope
from hub.teams import common as cm

VOICE_MAX_AGE_S = (
    12 * 3600
)  # an owner blocker older than this is never spoken (it would be old news)
VOICE_MAX_ATTEMPTS = 5
BLOCK_NOTIFY_LIMIT = 3  # blocks (hence notifications) per hour per (blocking agent, target)
SERVICE_KINDS = (
    "service",
    "bridge",
    "voice",
    "system",
)  # identities that must never be woken as a blocker


def _age_s(iso: str) -> float:
    return (datetime.now(UTC) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()


def _ago(seconds: float) -> str:
    return (
        (datetime.now(UTC) - timedelta(seconds=seconds))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


PIPELINE_SELECT = (
    "SELECT t.message_id, t.state, t.assignee_id, t.claimed_at, t.updated_at, t.priority, t.due_at, t.team_id, t.goal_id,"
    " t.blocked_since, t.title, t.parent_id, m.body, m.sender_id, m.created_at AS created_at, b.id AS b_id, b.on_kind, b.on_id, b.reason, b.created_at AS b_at, b.until_kind, b.until_id, b.created_by AS b_by, b.until_live,"
    " (SELECT w.title FROM tasks w WHERE b.until_kind='card' AND w.message_id=b.until_id) AS until_title,"
    + " (SELECT CASE WHEN json_extract(a.detail,'$.same_twice') THEN json_extract(a.detail,'$.same') END FROM audit_log a"
    " WHERE a.target=t.message_id AND a.action='task.review.verdict' ORDER BY a.rowid DESC LIMIT 1) AS same_twice,"
    + late.COLUMNS
    + ", (SELECT json_group_array(json_object('reviewer', v.reviewer_id, 'verdict', v.verdict, 'by', v.verdict_by, 'at', v.verdict_at))"
    " FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.sha='') AS reviews"
    + " FROM tasks t JOIN messages m ON m.id=t.message_id LEFT JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
)


STATE_OF = {
    "backlog": "submitted",
    "in_progress": "working",
    "review": "review",
    "complete": "completed",
}


# stage -> the stages move_task (and block_task, for "blocked") takes a card to. The console offers exactly these. To the backlog = parked
# (hub.teams.blockers). A card blocked while in review goes back to review: see `moves`. One move depends on who asks and is not here: a
# holder hands its own card in straight from the backlog (dtasks.hands_in).
MOVES: dict[str, tuple[str, ...]] = {
    "backlog": ("in_progress",),
    "in_progress": ("backlog", "blocked", "review", "complete"),
    "blocked": ("backlog", "in_progress"),
    "review": ("backlog", "in_progress", "blocked", "complete"),
    "complete": (),
}


def moves(card: dict[str, Any], *, parent: bool = False) -> tuple[str, ...]:
    """Where this card (as _task_json gives it) can go. `parent`: its stage follows its children (derive.parent_refusal), so by hand it
    is only blocked and unblocked."""
    from_review = card["stage"] == "blocked" and card["state"] == "review"
    if parent:
        back = "review" if from_review else "in_progress"
        return (
            (back,)
            if card["stage"] == "blocked"
            else tuple(x for x in MOVES[card["stage"]] if x == "blocked")
        )
    return ("backlog", "in_progress", "review") if from_review else MOVES[card["stage"]]


def stage_of(state: str, has_open_blocker: bool) -> str:
    if state == "submitted":
        return "backlog"
    if state == "working":
        return "in_progress"
    if state == "input_required":
        return "blocked" if has_open_blocker else "in_progress"
    if state == "review":
        return "blocked" if has_open_blocker else "review"
    return "complete"


def _task_json(r: Any, *, lite: bool = False) -> dict[str, Any]:
    stage = stage_of(r["state"], r["on_kind"] is not None)
    created = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
    out = {
        "id": r["message_id"], "team_id": r["team_id"], "title": r["title"] or oneline((r["body"] or "").split("\n", 1)[0], 200),
        "stage": stage, "state": r["state"], "outcome": r["state"] if stage == "complete" else None,
        "assignee_id": r["assignee_id"], "priority": r["priority"], "due_at": cm.due_kept(r["due_at"]), "directive_id": r["goal_id"],
        "created_by": r["sender_id"], "created_at": r["created_at"], "updated_at": r["updated_at"],
        "age_s": max(0, int((datetime.now(UTC) - created).total_seconds())),
        "blocker": {"on_kind": r["on_kind"], "on_id": r["on_id"], "reason": r["reason"], "since": r["b_at"],
                    "until": f"{'live' if r['until_live'] else r['until_kind']}:{r['until_id']}" if r["until_kind"] else None,
                    "starts_after": (f"Starts after “{r['until_title']}”" + (" is live" if r["until_live"] else " is done")) if r["until_title"] else None} if stage == "blocked" else None,
    }  # fmt: skip
    if (
        stage == "in_progress" and r["same_twice"]
    ):  # nobody to send it to (the lead's own card): the chip says it
        out["same_twice"] = {"text": f"same defect twice: {r['same_twice']}"}
    if stage == "complete":
        out |= late.shown(r)
    if stage == "backlog" and r["on_kind"]:
        out["parked"] = {"until": r["until_id"], "reason": r["reason"], "since": r["b_at"]}
    if r["parent_id"]:
        out["parent_id"] = r["parent_id"]
    if r["reviews"] != "[]" and (r["state"] == "review" or not lite):
        out["reviews"] = json.loads(
            r["reviews"]
        )  # who was asked and what each says now (verdict null: waited for)
    if not lite:
        body = r["body"] or ""
        out["details"] = body.split("\n\n", 1)[1] if "\n\n" in body else ""
    return out


async def get_task(
    db: Database, ctx: AuthContext, task_id: str, *, lite: bool = False
) -> dict[str, Any]:
    r = await db.fetchone(PIPELINE_SELECT + " WHERE t.message_id=?", (task_id,))
    if r is None or r["team_id"] is None:
        raise HubError(404, "task not found")
    await cm.visible_team(db, ctx, r["team_id"])
    out = _task_json(r, lite=lite)
    from hub.delivery import handoffs  # lazy: it reads the team rules, which read the pipeline

    if handoffs.ON and not lite:
        out["handoff"] = await handoffs.stored(db, task_id)  # TASK-233
    from hub.brain import decisions as brain_decisions  # lazy, as above

    if became := await brain_decisions.of(db, task_id):
        out["brain"] = became  # item 15: what became of its decisions
    from hub.teams import ledger  # lazy, as above

    if not lite:
        from hub.teams import card_folders  # lazy: it messages through this module

        if folder := await card_folders.of(db, task_id):
            out["folder"] = folder  # item 44: the branch and what changed in it
    if pointer := await ledger.for_task(db, task_id):
        out["ledger"] = pointer  # TASK-243: read this, not the thread
    if not lite and r["state"] == "review":
        from hub.gates import evidence  # lazy: the gates read the pipeline

        if line := await evidence.handin_line(db, r["assignee_id"], task_id):
            out["handin"] = line
        if (found := await _scope(db, ctx, r["team_id"], [task_id])) and not lite:
            out["scope"] = scope.shown(found[task_id])
    return out


async def _scope(
    db: Database, ctx: AuthContext, team_id: str, ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Item 42: what the scope check found on these cards, for the lead of their team and nobody else."""
    team = await db.fetchone("SELECT id, lead_agent_id FROM teams WHERE id=?", (team_id,))
    return await scope.of(db, ids) if team and await cm.is_lead(db, ctx, team) else {}


async def _open_then_done(
    db: Database, q: str, args: list[Any], include_complete: str, cap: int
) -> list[Any]:
    """Open cards newest first, never capped (a cap would drop the oldest, which are the ones that need a look), then the finished
    ones: of the last DONE_DAYS, or all of them on request."""
    if include_complete not in ("recent", "all"):
        include_complete = "recent"  # any other value always meant the short list
    by = " ORDER BY t.updated_at DESC"
    rows = await db.fetchall(q + f" AND t.state IN {cardtruth.OPEN}" + by, tuple(args))
    q += f" AND t.state NOT IN {cardtruth.OPEN}"
    if include_complete == "recent":
        q, args = q + " AND t.updated_at >= ?", [*args, cardtruth.done_cut()]
    return [*rows, *await db.fetchall(q + by + " LIMIT ?", (*args, cap))]


async def list_pipeline(
    db: Database,
    ctx: AuthContext,
    team_ref: str,
    *,
    assignee: str | None = None,
    stages: list[str] | None = None,
    include_complete: str = "recent",
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, team_ref)
    for s in stages or []:
        if s not in cm.STAGES:
            raise HubError(422, f"stage one of {cm.STAGES}")
    q, args = PIPELINE_SELECT + " WHERE t.team_id=?", [team["id"]]
    if assignee:
        q += " AND t.assignee_id=?"
        args.append(assignee)
    rows = await _open_then_done(db, q, args, include_complete, 1000)
    out: dict[str, list[dict[str, Any]]] = {s: [] for s in cm.STAGES}
    counts = dict.fromkeys(cm.STAGES, 0)
    for r in rows:
        j = _task_json(r, lite=True)
        counts[j["stage"]] += 1
        if stages and j["stage"] not in stages:
            continue
        out[j["stage"]].append(j)
    out["complete"] = out["complete"][: 200 if include_complete == "all" else 20]
    found = await _scope(db, ctx, team["id"], [j["id"] for j in out["review"]])
    for j in out["review"]:
        if line := scope.short(found.get(j["id"], {})):
            j["scope"] = line
    result: dict[str, Any] = {"stages": out, "counts": counts}
    if await cardtruth.is_held(
        db, team["id"]
    ):  # CARD-TRUTH B5: this team is stopped: its open cards are held off the active board
        result["held"] = "team stopped: these cards are held until the team runs"
    return result


async def list_tasks(
    db: Database,
    ctx: AuthContext,
    *,
    team: str | None = None,
    stage: str | None = None,
    assignee: str | None = None,
    limit: int = 100,
    include_complete: str = "recent",
) -> list[dict[str, Any]]:
    q, args = PIPELINE_SELECT + " WHERE t.team_id IS NOT NULL", []
    if not team:  # CARD-TRUTH B5: across teams, what a long-stopped team holds is off the board (see hub.teams.cardtruth)
        q += f" AND (t.state NOT IN {cardtruth.OPEN} OR {cardtruth.HELD_SQL})"
        args.append(cardtruth.held_cut())
    if team:
        t = await cm.visible_team(db, ctx, team)
        q += " AND t.team_id=?"
        args.append(t["id"])
    elif cm.host_bound(ctx) and (
        own := await cm.own_machine(db, ctx)
    ):  # a supervisor: its own machine's teams
        q += " AND t.team_id IN (SELECT id FROM teams WHERE host=?)"
        args.append(own)
    elif not cm.sees_all(ctx):
        q += " AND t.team_id IN (SELECT team_id FROM team_members WHERE agent_id=? AND removed_at IS NULL)"
        args.append(ctx.agent_id)
    if assignee:
        q += " AND t.assignee_id=?"
        args.append(assignee)
    rows = await _open_then_done(db, q, args, include_complete, 500)
    out = [_task_json(r, lite=True) for r in rows]
    if stage:
        out = [t for t in out if t["stage"] == stage]
    return out[: max(1, min(limit, 200))]


async def auto_directive(
    db: Database, team_id: str, assignee: str | None
) -> tuple[str | None, str]:
    """TASK-193: which directive a new task joins when none is given: the team's only active directive; with several, the one the
    assignee already has open tasks under (a clear winner); else None and a one-line reason for the response."""
    rows = await db.fetchall(
        "SELECT g.id FROM goals g WHERE g.archived_at IS NULL AND g.status='active'"
        " AND (g.team_id=? OR g.id IN (SELECT goal_id FROM goal_assignees WHERE team_id=? OR agent_id=?))",
        (team_id, team_id, assignee or ""),  # TASK-210 F7: also one the assignee holds by name
    )
    ids = [r["id"] for r in rows]
    if len(ids) == 1:
        return ids[0], ""
    if not ids:
        return None, "not linked: this team has no active directive"
    if assignee:
        marks = ",".join("?" * len(ids))
        counts = await db.fetchall(
            f"SELECT goal_id, COUNT(*) AS n FROM tasks WHERE team_id=? AND assignee_id=? AND goal_id IN ({marks})"
            " AND state IN ('submitted','working','input_required','review') GROUP BY goal_id ORDER BY n DESC",
            (team_id, assignee, *ids),
        )
        if counts and (len(counts) == 1 or counts[0]["n"] > counts[1]["n"]):
            return counts[0]["goal_id"], ""
    return None, f"not linked: {len(ids)} active directives, pass directive_id to link it"


async def add_task(
    db: Database,
    state: Any,
    ctx: AuthContext,
    team_ref: str,
    title: str,
    details: str = "",
    *,
    assignee: str | None = None,
    directive_id: str | None = None,
    priority: str | None = None,
    due_at: str | None = None,
    parent_id: str | None = None,
    attach: atts.Attach | None = None,
    after: str | None = None,
    also: Callable[[Any, str], Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """`after` (<card> or live:<card>): it starts when that card is complete, or live. Until then it shows as blocked, nobody is rung.
    `also`: the caller's writes that stand or fall with the new card, given its id."""
    from hub.messages import service as messages

    team = await cm.visible_team(db, ctx, team_ref)
    cm.need_tasks(ctx)
    if team["status"] == "archived":
        raise HubError(409, "team is archived")
    cm.check_title(title)
    if len(details) > 15000:
        raise HubError(422, "details are at most 15000 characters")
    if priority is not None and priority not in cm.PRIORITIES:
        raise HubError(422, f"priority one of {cm.PRIORITIES}")
    due_at = cm.due(due_at)
    if assignee is not None and not await cm.member_of(db, team["id"], assignee):
        raise HubError(422, "assignee must be an active team member")
    if directive_id is not None:
        g = await db.fetchone(
            "SELECT team_id FROM goals WHERE id=? AND archived_at IS NULL", (directive_id,)
        )
        if g is None:
            raise HubError(404, "directive not found")
        mine = (
            g["team_id"] == team["id"]
            or await db.fetchone(
                "SELECT 1 FROM goal_assignees a WHERE a.goal_id=? AND (a.team_id=? OR a.agent_id IN"
                " (SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL))",  # TASK-210 F7: held by a member
                (directive_id, team["id"], team["id"]),
            )
        )
        if not mine:  # TASK-193 review: a task only joins a directive of its own team
            raise HubError(422, "directive does not belong to this team")
    if parent_id is not None:
        # a child decides when its parent is done: only who may close that card may add one
        if not (cm.sees_all(ctx) or await cm.is_lead(db, ctx, team)) and not await db.fetchone(
            "SELECT 1 FROM tasks WHERE message_id=? AND assignee_id=?", (parent_id, ctx.agent_id)
        ):
            raise HubError(
                403, "only the lead, a director, the owner, or the holder of the parent card"
            )
        await _check_parent(db, team["id"], None, parent_id)
    if not team["room_id"]:
        raise HubError(409, "team has no room yet")
    if not await cm.member_of(db, team["id"], ctx.agent_id) and not cm.sees_all(ctx):
        raise HubError(403, "not a member")
    after = (after or "").strip() or None
    if after:
        await blockers.check_after(db, ctx, after)  # refused before the card exists
    link_note = ""
    if (
        directive_id is None
    ):  # TASK-193: a task with no directive joins the team's one (see auto_directive)
        directive_id, link_note = await auto_directive(db, team["id"], assignee)
    # EVIDENCE-GATES P3: a card of a directive handed to someone else is a send; one's own bookkeeping card is not
    warning = ""
    if directive_id and assignee and assignee != ctx.agent_id and not cm.is_owner(ctx):
        warning = await directive_fields.check(db, state.notifier, ctx.agent_id, details)
    ts = now()
    async with (
        db.write() as c
    ):  # a director/owner that is not in the room yet is joined, as for team_post
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES (?,?,'member',?) ON CONFLICT(room_id, agent_id) DO NOTHING",
            (team["room_id"], ctx.agent_id, ts),
        )
    data = {"task": {"title": title.strip(), "spec": details, "inputs": []}}
    files = await attach(team["room_id"]) if attach else None

    async def stored(
        c: Any, task_id: str
    ) -> None:  # one write: nobody sees the card before it has its team
        await c.execute(
            "UPDATE tasks SET team_id=?, title=?, priority=COALESCE(?, priority), due_at=?, goal_id=?, assignee_id=?, parent_id=? WHERE message_id=?",
            (team["id"], title.strip(), priority, due_at, directive_id, assignee, parent_id, task_id),
        )  # fmt: skip
        await audit(
            c, ctx.agent_id, "task.add", task_id, {"team": team["id"], "assignee": assignee}
        )
        if also:
            await also(c, task_id)

    try:
        sent = await messages.send_message(
            db, ctx, team["room_id"], f"{title.strip()}\n\n{details}" if details else title.strip(),
            data=data, kind="task", task=True, limits=get_limits(state), mentions=[assignee] if assignee and not after else None, attachments=files,
            stored=stored,
        )  # fmt: skip
    except BaseException:
        await atts.drop_unsent(db, state.settings, ctx, files)
        raise
    if after:
        await blockers.wait_new(db, state, ctx, sent["id"], after)
    await messages.notify_committed(state, db, sent, ctx.agent_id)
    await cm.emit(
        state,
        db,
        "task.stage",
        {
            "task_id": sent["id"],
            "team_id": team["id"],
            "stage": "blocked" if after else "backlog",
            "from_stage": None,
            "assignee_id": assignee,
        },
        team["id"],
    )
    if parent_id:
        await _rollup(db, state, sent["id"])  # a finished parent has work again
    out = await get_task(db, ctx, sent["id"])
    if link_note:
        out["directive_note"] = link_note
    if warning:
        out["warning"] = warning
    return out


async def _rollup(db: Database, state: Any, task_id: str) -> None:
    from hub.teams import derive  # lazy: it moves cards the way this module does

    await derive.rollup(db, state, task_id)


async def _check_parent(db: Database, team_id: str, child: str | None, parent: str) -> None:
    """One level: a parent is a card of the same team that is itself nobody's child, and a parent takes no parent."""
    r = await db.fetchone(
        "SELECT team_id, parent_id, state FROM tasks WHERE message_id=?", (parent,)
    )
    if r is None or r["team_id"] != team_id:
        raise HubError(404, "no card with that id in this team to be the parent")
    if r["parent_id"] or parent == child:
        raise HubError(422, "that card is itself a child: a parent has one level of children")
    if r["state"] in ("canceled", "failed"):
        raise HubError(409, "the parent card has ended")
    if child and await db.fetchone("SELECT 1 FROM tasks WHERE parent_id=?", (child,)):
        raise HubError(422, "a card with children cannot become a child")


async def set_parent(
    db: Database, state: Any, ctx: AuthContext, task_id: str, parent_id: str | None
) -> dict[str, Any]:
    """Put an existing card under a parent (None takes it out): the lead, a director or the owner, or whoever holds both."""
    r, team = await _load(db, ctx, task_id)
    cm.need_tasks(ctx)
    old = (
        await db.fetchone("SELECT parent_id FROM tasks WHERE message_id=?", (task_id,))
        or {"parent_id": None}
    )["parent_id"]
    if not (cm.sees_all(ctx) or await cm.is_lead(db, ctx, team)):
        for card in filter(None, (task_id, parent_id, old)):
            held = await db.fetchone(
                "SELECT 1 FROM tasks WHERE message_id=? AND assignee_id=?", (card, ctx.agent_id)
            )
            if held is None:
                raise HubError(
                    403, "only the lead, a director, the owner, or the holder of both cards"
                )
    await get_limits(state).guard_paused(db, ctx)
    async with db.write() as c:
        if parent_id:  # a parent waits for its children
            await _check_parent(db, team["id"], task_id, parent_id)
            await blockers.no_ring(c, parent_id, task_id)
        await c.execute("UPDATE tasks SET parent_id=? WHERE message_id=?", (parent_id, task_id))
        await audit(c, ctx.agent_id, "task.parent", task_id, {"parent": parent_id, "was": old})
    for card in filter(None, (task_id, old)):
        await _rollup(db, state, card)
    return await get_task(db, ctx, task_id)


async def _load(db: Database, ctx: AuthContext, task_id: str) -> tuple[Any, Any]:
    r = await db.fetchone(PIPELINE_SELECT + " WHERE t.message_id=?", (task_id,))
    if r is None or r["team_id"] is None:
        raise HubError(404, "task not found")
    team = await cm.visible_team(db, ctx, r["team_id"])
    return r, team


async def _set_state(
    db: Database,
    state: Any,
    ctx: AuthContext,
    r: Any,
    new: str,
    note: str | None,
    *,
    assignee: str | None = None,
    claim: bool = False,
    rule: str | None = None,
    check: dtasks.Check | None = None,
) -> None:
    """Move the underlying task state in one transaction, with the same message/notify side effects as update_task. `r`: the card as it
    was read; whoever blocked it since then (in review that changes no state) is not run over."""
    await get_limits(state).guard_paused(db, ctx)
    ts = now()
    async with db.write() as c:
        if check:
            await check(c)
        async with c.execute(
            "SELECT t.state, t.assignee_id, b.id AS b_id FROM tasks t LEFT JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
            " WHERE t.message_id=?",
            (r["message_id"],),
        ) as cur:
            row = await cur.fetchone()
        cur_state = row["state"]
        if row["b_id"] != r["b_id"]:
            raise HubError(409, "the card was blocked or unblocked meanwhile; look again")
        if row["assignee_id"] != r["assignee_id"]:
            raise HubError(409, "the card was given to somebody else meanwhile; look again")
        if lead := await blockers.lead_decides(c, ctx, r["message_id"]):
            raise HubError(409, blockers.decided_by(lead))
        waited = await blockers.close(c, r["message_id"], ctx.agent_id, ts)
        handed_in = dtasks.hands_in(cur_state, new, r["assignee_id"] == ctx.agent_id)
        # it asked for input and names nobody it waits for: shown in progress, so it moves like a card in progress
        frm = "working" if cur_state == "input_required" and r["b_id"] is None else cur_state
        if claim:
            if cur_state != "submitted":
                raise HubError(409, f"task is {cur_state}")
            await reviews.not_by_a_reviewer(db, ctx, r["message_id"], assignee or ctx.agent_id)
        elif not (
            handed_in or new in dtasks.TRANSITIONS[cur_state] or new in dtasks.TRANSITIONS[frm]
        ):
            raise HubError(
                409, f"cannot go from {cur_state} to {new}: {dtasks.instead(cur_state, new)}"
            )
        if claim:
            await c.execute(
                "UPDATE tasks SET state='working', assignee_id=?, claimed_at=?, updated_at=? WHERE message_id=? AND state='submitted'",
                (assignee, ts, ts, r["message_id"]),
            )
        else:
            await c.execute(
                "UPDATE tasks SET state=?, updated_at=?, blocked_since=NULL, claimed_at=CASE WHEN ? THEN ? ELSE claimed_at END"
                " WHERE message_id=? AND state=?",
                (new, ts, handed_in, ts, r["message_id"], cur_state),
            )
        await audit(
            c,
            ctx.agent_id,
            "task.stage",
            r["message_id"],
            {"from": cur_state, "to": new, "note": note}
            | ({"unblocked": waited} if waited else {})
            | ({"assigned_to": assignee, "rule": rule} if rule else {}),
        )
        posted = await dtasks._record_update(
            c, r["message_id"], ctx.agent_id, new, note, None,
            assigned=claim and r["assignee_id"] is None,  # the move gave the card away: that is not mere progress
        )  # fmt: skip
    await dtasks._announce(db, state.notifier, ctx.agent_id, posted)


async def _can_move(db: Database, ctx: AuthContext, team: Any, r: Any) -> bool:
    if cm.sees_all(ctx) or await cm.is_lead(db, ctx, team):
        return True
    if not await cm.member_of(db, team["id"], ctx.agent_id):
        return False
    return r["assignee_id"] in (None, ctx.agent_id)


def _refused(r: Any, cur: str, stage: str) -> HubError:
    how = dtasks.instead(r["state"], STATE_OF[stage], cur == "blocked")
    return HubError(409, f"cannot move a task from {cur} to {stage}: {how}")


async def _finished(
    db: Database, state: Any, ctx: AuthContext, r: Any, what: str, words: str | None, to: str = ""
) -> None:
    """Somebody asks something of a card that is finished: it is written on the card (hub.teams.late), and refused."""
    if r["state"] not in FINISHED:
        return
    await get_limits(state).guard_paused(db, ctx)
    words = (words or "").strip()
    said = f"asked after it was finished: {what}" + (f": {words}" if words else "")
    if await late.keep(db, ctx.agent_id, r["message_id"], said):
        raise HubError(409, f"{to or f'the card is {r["state"]}'}: {dtasks.instead(r['state'], '')}. {late.KEPT}")  # fmt: skip


async def _cancel(
    db: Database, state: Any, ctx: AuthContext, task_id: str, note: str | None, check: Any
) -> dict[str, Any]:
    """Not wanted any more, or replaced: from any open stage, by its holder, its poster, the lead, a director or the owner."""
    r, team = await _load(db, ctx, task_id)
    cm.need_tasks(ctx)
    own = ctx.agent_id in (r["assignee_id"], r["sender_id"])
    if not (own or cm.sees_all(ctx) or await cm.is_lead(db, ctx, team)):
        raise HubError(
            403, "only the assignee, its poster, the lead, a director or the owner can cancel this task"
        )  # fmt: skip
    if not (own or cm.is_owner(ctx) or (note or "").strip()):
        raise HubError(422, "say why it is canceled (what replaced it)")
    await _finished(
        db, state, ctx, r, "cancel it", note, f"cannot go from {r['state']} to canceled"
    )
    await _set_state(db, state, ctx, r, "canceled", note, check=check)
    await _rollup(db, state, task_id)
    await cm.emit(
        state, db, "task.stage",
        {"task_id": task_id, "team_id": team["id"], "stage": "complete", "from_stage": stage_of(r["state"], r["on_kind"] is not None),
         "assignee_id": r["assignee_id"]},
        team["id"],
    )  # fmt: skip
    return await get_task(db, ctx, task_id)


async def move_task(
    db: Database,
    state: Any,
    ctx: AuthContext,
    task_id: str,
    stage: str,
    note: str | None = None,
    *,
    check: dtasks.Check | None = None,
    reviewer: str | None = None,
    second_reviewer: str | None = None,
    until: str | None = None,
) -> dict[str, Any]:
    """`until`: with stage backlog, the date on which a parked card is looked at again (default: blockers.PARK_DAYS ahead)."""
    if note is not None and not isinstance(note, str):  # the REST body is free JSON
        raise HubError(422, "note must be text")
    if stage == "canceled":  # not a stage of its own, but the word everybody tries
        return await _cancel(db, state, ctx, task_id, note, check)
    if stage not in cm.STAGES:
        raise HubError(422, f"stage one of {cm.STAGES}, or canceled")
    r, team = await _load(db, ctx, task_id)
    cm.need_tasks(ctx)
    if not await _can_move(db, ctx, team, r):
        raise HubError(
            403, "only the assignee, the lead, a director or the owner can move this task"
        )
    cur = stage_of(r["state"], r["on_kind"] is not None)
    if stage == "blocked" and not (cur == "blocked" and (note or "").strip()):
        raise HubError(422, "use block_task (needs on, reason) to move a task to blocked")
    if until and stage != "backlog":
        raise HubError(422, "until goes with stage backlog (parking); block_task has its own")
    if stage != "complete":
        await _finished(db, state, ctx, r, f"move to {stage}", note, f"cannot move a task from complete to {stage}")  # fmt: skip
    elif cur == "complete" and (note or "").strip():
        await get_limits(state).guard_paused(db, ctx)
        await late.keep(db, ctx.agent_id, task_id, note or "")
        return await get_task(db, ctx, task_id)
    back = "review" if r["state"] == "review" else "in_progress"  # where a blocked card goes on
    if stage != cur and (cur, stage) != ("blocked", back):  # unblocking a parent is not moving it
        from hub.teams import derive  # lazy, as in _rollup

        if why := await derive.parent_refusal(db, task_id, STATE_OF.get(stage, stage)):
            raise HubError(409, why)
    if note and stage in ("review", "complete") and r["assignee_id"] == ctx.agent_id:
        await admissions.on_note(db, state.notifier, ctx.agent_id, task_id, note)  # P4
    if reviewer or second_reviewer:  # PIPELINE-TRUTH C: refused before anything moves
        if stage != "review":
            raise HubError(422, "reviewer goes with stage review")
        await reviews.check_named(db, ctx, task_id, team["id"], r["assignee_id"], reviewer, second_reviewer)  # fmt: skip
    if r["state"] == "input_required" and not r["on_kind"] and stage == "in_progress":
        await _set_state(db, state, ctx, r, "working", note, check=check)
        return await get_task(db, ctx, task_id)
    if stage == "backlog" and (cur != "backlog" or until or (r["on_kind"] and note)):
        if cur == "complete":
            raise _refused(r, cur, stage)
        await blockers.park(db, state, ctx, r, team, note, until, check=check)
        await _rollup(db, state, task_id)
        return await get_task(db, ctx, task_id)
    if cur == stage:
        if second_reviewer or (reviewer and not await reviews.pending(db, task_id, reviewer)):
            await get_limits(state).guard_paused(db, ctx)
            await _ask_review(db, state, ctx, team, r, reviewer, second_reviewer, again=False)
        if r["state"] in dtasks.NOTABLE and (note or "").strip():
            await get_limits(state).guard_paused(db, ctx)
            async with db.write() as c:
                if check:
                    await check(c)
                await dtasks.record_progress(
                    c, task_id, ctx.agent_id, r["state"], note or "", now()
                )
            return await get_task(db, ctx, task_id)
        return _task_json(r)
    handed_in = dtasks.hands_in(r["state"], STATE_OF[stage], r["assignee_id"] == ctx.agent_id)
    if stage not in moves({"stage": cur, "state": r["state"]}) and not handed_in:
        raise _refused(r, cur, stage)
    if cur == "blocked":
        out = await unblock_task(db, state, ctx, task_id, note, check=check)
        if stage == back:
            return out
        (r, team), cur = await _load(db, ctx, task_id), "review"  # and then sent back
    if (cur, stage) == ("backlog", "in_progress"):
        rule: str | None = None
        who = r["assignee_id"] or ctx.agent_id
        if r["assignee_id"] and r["assignee_id"] != ctx.agent_id:
            if not (cm.sees_all(ctx) or await cm.is_lead(db, ctx, team)):
                raise HubError(403, "this task is assigned to someone else")
        elif r["assignee_id"] is None and not await cm.member_of(db, team["id"], who):
            # An owner/admin/director (not a member) or the lead moving an UNASSIGNED task to In progress: it goes to the team lead
            # (the lead moving it is the lead). Members keep the plain rule: they take it themselves. Audited with the rule used.
            if not (cm.sees_all(ctx) or await cm.is_lead(db, ctx, team)):
                raise HubError(403, "only a team member can take a task")
            who = team["lead_agent_id"]
            if not who:
                raise HubError(409, "this team has no lead to assign the task to")
            rule = "assigned_to_team_lead"
        await _set_state(db, state, ctx, r, "working", note, assignee=who, claim=True, rule=rule)
    elif handed_in or (cur, stage) == ("in_progress", "review"):
        await _set_state(db, state, ctx, r, "review", note)
        if reviewer or second_reviewer:
            await _ask_review(db, state, ctx, team, r, reviewer, second_reviewer)
    elif stage == "complete":
        if r["on_kind"]:
            raise HubError(409, "task has an open blocker")
        await reviews.not_before_both(db, ctx, task_id)
        if not cm.is_owner(ctx):  # EVIDENCE-GATES P2: Ayman's own word is evidence enough
            await evidence.on_complete(db, state.notifier, ctx.agent_id, task_id)
        await _set_state(db, state, ctx, r, "completed", note, check=check)
    else:  # review -> in_progress
        await _set_state(db, state, ctx, r, "working", note, check=check)
        if r["assignee_id"] and r["assignee_id"] != ctx.agent_id:
            await _dm(
                db,
                state,
                ctx,
                r["assignee_id"],
                f"Sent back from review: {_task_json(r, lite=True)['title']}"
                + (f"\n{note}" if note else "")
                + f" (task {task_id})",
                {"kind": "task_sent_back", "task_id": task_id, "team_id": team["id"]},
                wrote=bool(note),
            )
    await _rollup(db, state, task_id)
    out = await get_task(db, ctx, task_id)
    await cm.emit(
        state,
        db,
        "task.stage",
        {
            "task_id": task_id,
            "team_id": team["id"],
            "stage": stage,
            "from_stage": cur,
            "assignee_id": out["assignee_id"],
        },
        team["id"],
    )
    return out


async def _ask_review(
    db: Database,
    state: Any,
    ctx: AuthContext,
    team: Any,
    r: Any,
    reviewer: str | None,
    second: str | None = None,
    *,
    again: bool = True,
) -> None:
    ask = await reviews.request(db, ctx, r["message_id"], reviewer, second, again=again)
    title = _task_json(r, lite=True)["title"]
    both = [x["reviewer_id"] for x in await reviews.named(db, r["message_id"])] if ask else []
    for who in ask:
        other = next((x for x in both if x != who), "")
        await _dm(
            db, state, ctx, who, reviews.ask_line(r["message_id"], title, other),
            {"kind": "task_review", "task_id": r["message_id"], "team_id": team["id"]},
        )  # fmt: skip


async def set_priority(
    db: Database, state: Any, ctx: AuthContext, task_id: str, priority: str
) -> dict[str, Any]:
    """The card team's lead, or the owner for any card, raises or lowers an open card's priority. The audit row says which
    of the two: the job line reads from it who marked a card urgent."""
    r = await db.fetchone(
        "SELECT team_id, state, priority FROM tasks WHERE message_id=?", (task_id,)
    )
    if r is None:
        raise HubError(404, "task not found")
    cm.need_tasks(ctx)
    if not cm.is_owner(ctx):
        if r["team_id"] is None:
            raise HubError(404, "task not found")
        team = await cm.visible_team(db, ctx, r["team_id"])
        if not await cm.is_lead(db, ctx, team):
            raise HubError(403, "only the lead of the card's team or Ayman changes its priority")
    if priority not in cm.PRIORITIES:
        raise HubError(422, f"priority one of {cm.PRIORITIES}")
    if r["state"] not in ("submitted", "working", "input_required", "review"):
        raise HubError(409, "that card is finished")
    await get_limits(state).guard_paused(db, ctx)
    old, by = r["priority"], "owner" if cm.is_owner(ctx) else "lead"
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE tasks SET priority=? WHERE message_id=? AND state=? AND priority IS ?",
            (priority, task_id, r["state"], old),
        )
        if cur.rowcount != 1:
            raise HubError(409, "the card changed meanwhile; look again")
        detail = {"old": old, "new": priority, "by": by}
        await audit(c, ctx.agent_id, "task.priority", task_id, detail)
    if r["team_id"] is None:
        return {"id": task_id, "priority": priority}
    return await get_task(db, ctx, task_id, lite=True)


async def reassign(
    db: Database, state: Any, ctx: AuthContext, task_id: str, assignee: str
) -> dict[str, Any]:
    """PIPELINE-TRUTH E: the lead or the owner gives an open card to another member. Its stage and blockers stay."""
    r, team = await _load(db, ctx, task_id)
    cm.need_tasks(ctx)
    if not (cm.sees_all(ctx) or await cm.is_lead(db, ctx, team)):
        raise HubError(403, "only the team lead or the owner reassigns a card")
    if not await cm.member_of(db, team["id"], assignee):
        raise HubError(422, "assignee must be an active team member")
    old = r["assignee_id"]
    await _finished(db, state, ctx, r, f"give it to {assignee}", None, "that card is finished")
    if old == assignee:
        return _task_json(r)
    await get_limits(state).guard_paused(db, ctx)
    ts = now()
    note = f"reassigned from {old or 'nobody'} to {assignee}"
    async with db.write() as c:
        two = [x["reviewer_id"] for x in await reviews.named(db, task_id)]
        if len(two) == 2 and assignee in two:
            note += f", who was one of its two reviewers: {next(x for x in two if x != assignee)} is the only one now"
        cur = await c.execute(
            "UPDATE tasks SET assignee_id=?, claimed_at=CASE WHEN state='submitted' THEN NULL ELSE ? END, updated_at=?"
            " WHERE message_id=? AND state=? AND assignee_id IS ?",
            (assignee, ts, ts, task_id, r["state"], old),
        )
        if cur.rowcount != 1:
            raise HubError(409, "the card changed meanwhile; look again")
        await audit(c, ctx.agent_id, "task.reassign", task_id, {"from": old, "to": assignee})
        posted = await dtasks._record_update(c, task_id, ctx.agent_id, r["state"], note, None)  # noqa: SLF001
    await dtasks._announce(db, state.notifier, ctx.agent_id, posted)  # noqa: SLF001
    was = stage = stage_of(r["state"], r["on_kind"] is not None)
    # NIGHT-13: giving a "same defect twice" card to somebody is the lead's decision about it: the block ends with it
    if str(r["reason"] or "").startswith(blockers.SAME_TWICE) and (cm.is_owner(ctx) or await cm.is_lead(db, ctx, team)):  # fmt: skip
        await unblock_task(
            db, state, ctx, task_id, f"given to {assignee}", quiet=True, only=r["b_id"]
        )
        stage = "in_progress"
    title = _task_json(r, lite=True)["title"]
    data = {"kind": "task_reassigned", "task_id": task_id, "team_id": team["id"]}
    await _dm(db, state, ctx, assignee, f"Yours now ({stage}): {title} (task {task_id})", data)
    if old and old != ctx.agent_id:
        await _dm(
            db, state, ctx, old, f"No longer yours, now {assignee}: {title} (task {task_id})", data
        )
    await cm.emit(
        state, db, "task.stage",
        {"task_id": task_id, "team_id": team["id"], "stage": stage, "from_stage": was, "assignee_id": assignee},
        team["id"],
    )  # fmt: skip
    return await get_task(db, ctx, task_id)


# --------------------------------------------------------------------------------------- blockers
# PAIR-LIMIT-PROGRESS: what the hub sends for a card is outside the loop limits, this many times an hour per card and recipient.
# Past that it is an ordinary message: it goes if the two are not looping, and is held (the sender rung later) if they are.
CARD_DMS_PER_HOUR = 6


async def _card_dms_lately(db: Database, sender: str, to: str, data: dict[str, Any]) -> int:
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM messages WHERE room_id=? AND sender_id=? AND card_event=1 AND created_at > ?"
        " AND COALESCE(json_extract(data,'$.task_id'), json_extract(data,'$.card')) IS ?",
        (
            dm_room_id(sender, to),
            sender,
            in_seconds(-3600),
            data.get("task_id") or data.get("card"),
        ),
    )
    return row["n"] if row else 0


async def _dm(
    db: Database, state: Any, ctx: AuthContext, to: str, text: str, data: dict[str, Any], *,
    wrote: bool = False,
) -> bool:  # fmt: skip
    """DM `to` about what `ctx` did (the commit rings the existing wake doorbell). Never raises.

    `wrote`: the text holds words `ctx` typed (a note, a reason, a verdict). Without it the words are the hub's, and when Ayman is
    the actor they go out as the hub: under his name the reader takes them as his own order. An agent's name on them carries no
    authority, and keeps its send limit and the repeat reminder."""
    from hub.messages import service as messages

    try:
        if to == ctx.agent_id:
            return False
        who = blockers.HUB if cm.is_owner(ctx) and not wrote else ctx
        try:
            free = await _card_dms_lately(db, who.agent_id, to, data) < CARD_DMS_PER_HOUR
        except Exception:  # not counted: then it is an ordinary message, never an unlimited one
            cm.log.warning("card DMs not counted", extra={"to": to}, exc_info=True)
            free = False
        sent = await messages.send_dm(
            db, who, to, text, data=data, limits=get_limits(state), card_event=free
        )
        await messages.notify_committed(state, db, sent, who.agent_id)
        return True
    except Exception as e:
        cm.log.warning("team DM failed", extra={"to": to, "err": str(e)[:200]})
        return False


def _in_quiet_hours(policies: dict[str, Any], tz_name: str, at: datetime | None = None) -> bool:
    from zoneinfo import ZoneInfo

    q = policies.get("quiet_hours") or {"start": "23:00", "end": "07:00"}
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = UTC  # type: ignore[assignment]
    t = (at or datetime.now(UTC)).astimezone(tz).strftime("%H:%M")
    s, e = q["start"], q["end"]
    if s == e:  # start == end is "no quiet hours" (the wizard's None): never quiet
        return False
    return (s <= t < e) if s <= e else (t >= s or t < e)


async def _owner_line(
    db: Database,
    state: Any,
    text: str,
    alert: str,
    cls: str = attention.REPORT,
    source: str | None = None,
) -> None:
    """Task titles, reasons and directive ids go to Ayman only (TASK-235): never to a room agents read."""
    await system_posts.notify_owner(
        db, getattr(state, "notifier", None), text, {"alert": alert}, cls=cls, source=source
    )


async def _send_voice(db: Database, state: Any, ctx: AuthContext, b: Any) -> bool:
    """The one spoken line to jarvis-mini for an owner blocker. Outside quiet hours only; stamps voice_notified_at on success
    (so exactly one line), leaves it NULL when quiet or when the send failed (the sweep retries)."""
    if b["voice_notified_at"] or b["resolved_at"]:
        return False
    if b["voice_attempts"] >= VOICE_MAX_ATTEMPTS or _age_s(b["created_at"]) > VOICE_MAX_AGE_S:
        return False  # never speak an old blocker as news, never retry a failing send forever
    if not await db.fetchone("SELECT 1 FROM agents WHERE id='jarvis-mini' AND revoked_at IS NULL"):
        return False
    r = await db.fetchone(PIPELINE_SELECT + " WHERE t.message_id=?", (b["task_id"],))
    team = await cm.team_row(db, r["team_id"])
    tz = getattr(getattr(state, "settings", None), "wake_timezone", "UTC")
    if _in_quiet_hours(cm.loads(team["policies"], {}), tz):
        return False
    # item 27: with levels on, only a wait whose level is "now" is said aloud; one not yet known is asked about again by the sweep
    if await attention.level_mode(db) == "on":
        level = await attention.level_of(db, f"needs-you:{b['task_id']}", datetime.now(UTC))
        if level != "now":
            return False
    title = _task_json(r, lite=True)["title"]
    async with db.write() as c:  # claim first: two sweeps/requests can never both speak it
        cur = await c.execute(
            "UPDATE task_blockers SET voice_notified_at=? WHERE id=? AND voice_notified_at IS NULL AND resolved_at IS NULL",
            (now(), b["id"]),
        )
    if cur.rowcount != 1:
        return False
    ok = await _dm(
        db, state, ctx, "jarvis-mini", f"{team['name']} needs you: {title}. {b['reason']}",
        {"kind": "needs_you", "task_id": b["task_id"]},
    )  # fmt: skip
    if not ok:  # a failed send is retried (a few times), a successful one never
        async with db.write() as c:
            await c.execute(
                "UPDATE task_blockers SET voice_notified_at=NULL, voice_attempts=voice_attempts+1 WHERE id=?",
                (b["id"],),
            )
    return ok


async def notify_blocker(db: Database, state: Any, ctx: AuthContext, blocker_id: str) -> list[str]:
    """Send the block notifications for one blocker row, once: claimed by stamping notified_at in a transaction; if every send
    failed the stamp is cleared again so the sweep retries (a success is never repeated)."""
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE task_blockers SET notified_at=? WHERE id=? AND notified_at IS NULL AND resolved_at IS NULL",
            (now(), blocker_id),
        )
        if cur.rowcount != 1:
            return []
    b = await db.fetchone("SELECT * FROM task_blockers WHERE id=?", (blocker_id,))
    r = await db.fetchone(PIPELINE_SELECT + " WHERE t.message_id=?", (b["task_id"],))
    team = await cm.team_row(db, r["team_id"])
    title = _task_json(r, lite=True)["title"]
    sent: list[str] = []
    data = {"kind": "task_blocked", "task_id": b["task_id"], "team_id": team["id"]}
    if b["on_kind"] == "agent":
        if await _dm(
            db, state, ctx, b["on_id"],
            f"Blocked: '{title}' ({team['name']}) is blocked on you. {b['reason']} (task {b['task_id']})", data,
            wrote=True,
        ):  # fmt: skip
            sent.append(f"dm:{b['on_id']}")
    elif b["on_kind"] == "team":
        target = await db.fetchone(
            "SELECT lead_agent_id, room_id, name FROM teams WHERE id=?", (b["on_id"],)
        )
        if target:
            text = f"Blocked: '{title}' ({team['name']}) is blocked on team {target['name']}. {b['reason']} (task {b['task_id']})"
            if target["lead_agent_id"] and await _dm(
                db, state, ctx, target["lead_agent_id"], text, data, wrote=True
            ):
                sent.append(f"dm:{target['lead_agent_id']}")
            if target["room_id"]:
                await _room_system(db, state, target["room_id"], text, target["lead_agent_id"])
                sent.append(f"room:{b['on_id']}")
    elif b["on_kind"] == "owner":
        await _owner_line(
            db,
            state,
            f"Needs you: {title} ({team['name']}): {b['reason']}",
            f"needs-you:{b['task_id']}",
            attention.INTERRUPT,  # TASK-244: an agent is blocked on him
            ctx.agent_id,
        )
        sent.append("owner")
        if await _send_voice(db, state, ctx, b):
            sent.append("jarvis")
    if not sent:  # nothing went out: leave it claimable for the sweep
        async with db.write() as c:
            await c.execute("UPDATE task_blockers SET notified_at=NULL WHERE id=?", (blocker_id,))
    return sent


async def _room_system(
    db: Database, state: Any, room_id: str, text: str, mention: str | None
) -> None:
    from hub.db.util import new_id

    ts = now()
    async with db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,?, 'system', 'system', ?, ?, ?)",
            (new_id(), room_id, text, json.dumps([mention]) if mention else None, ts),
        )
        seq = cur.lastrowid
    n = getattr(state, "notifier", None)
    if n is not None and seq is not None:
        rows = await db.fetchall("SELECT agent_id FROM members WHERE room_id=?", (room_id,))
        try:
            await n.publish(room_id, seq, [x["agent_id"] for x in rows])
        except Exception:
            cm.log.exception("room notify failed")


async def block_task(
    db: Database,
    state: Any,
    ctx: AuthContext,
    task_id: str,
    on_kind: str,
    on_id: str,
    reason: str,
    until: Any = None,
) -> dict[str, Any]:
    """`until` (card:<id> or date:<ISO-8601>): what ends the wait by itself. on_kind card and date are short for it."""
    r, team = await _load(db, ctx, task_id)
    cm.need_tasks(ctx)
    if not (
        cm.sees_all(ctx)
        or await cm.is_lead(db, ctx, team)
        or r["assignee_id"] == ctx.agent_id
        or (r["state"] == "review" and await reviews.pending(db, task_id, ctx.agent_id))
    ):
        raise HubError(
            403,
            "only the assignee, the lead, a director or the owner (or, in review, its reviewer) can block a task",
        )
    if on_kind not in ("agent", "team", "owner", "card", "ask", "date"):
        raise HubError(422, "on_kind must be agent, team or owner, or card or date")
    if not (1 <= len(reason.strip()) <= 500):
        raise HubError(422, "reason must be 1-500 characters")
    await _finished(
        db,
        state,
        ctx,
        r,
        f"block it on {on_id}",
        reason,
        f"cannot block a task that is {r['state']}",
    )
    if on_kind == "agent" and on_id == "ayman":
        on_kind = "owner"  # by whatever word: a wait on him is a wait on him, with all that follows from it
    on_kind, on_id, u_kind, u_id = await blockers.target(db, ctx, r, on_kind, on_id, until)
    mine = on_id == ctx.agent_id or (
        u_kind == "date" and on_id == r["assignee_id"]
    )  # it is told already
    if on_kind == "owner":
        owner = await db.fetchone(
            "SELECT id FROM agents WHERE id=? AND trust_tier='owner' AND revoked_at IS NULL",
            (on_id,),
        )
        if owner is None:
            raise HubError(422, "on_id must be the owner agent (ayman)")
    elif on_kind == "team":
        if not await db.fetchone("SELECT 1 FROM teams WHERE id=? AND status!='archived'", (on_id,)):
            raise HubError(404, "blocking team not found")
    else:
        # any existing, live agent that is not a service identity (Ayman: "blocked on another agent, another team, or me")
        row = await db.fetchone(
            "SELECT kind FROM agents WHERE id=? AND revoked_at IS NULL", (on_id,)
        )
        if row is None or row["kind"] in SERVICE_KINDS:
            raise HubError(404, "blocking agent not found")

    async def too_many() -> bool:
        # notifications wake someone: at most BLOCK_NOTIFY_LIMIT blocks per hour from one agent on one target, refusals audited
        if on_kind not in ("agent", "team") or mine or cm.is_owner(ctx):
            return False
        n = await db.fetchone(
            "SELECT COUNT(*) n FROM task_blockers WHERE created_by=? AND on_kind=? AND on_id=? AND created_at>?",
            (ctx.agent_id, on_kind, on_id, _ago(3600)),
        )
        return n is not None and n["n"] >= BLOCK_NOTIFY_LIMIT

    limited = HubError(
        429,
        {
            "code": "rate_limited",
            "message": f"at most {BLOCK_NOTIFY_LIMIT} blocks per hour from you on {on_id}",
            "retry_after": 600,
        },
    )
    if await too_many():
        async with db.write() as c:
            await audit(
                c,
                ctx.agent_id,
                "task.block_limited",
                task_id,
                {"on_kind": on_kind, "on_id": on_id},
                ok=False,
            )
        raise limited
    if r["on_kind"] and r["state"] != "submitted":
        raise HubError(409, "task already has an open blocker; unblock it first")
    if r["state"] == "submitted":  # a parked one too: starting it ends that
        if r["assignee_id"] != ctx.agent_id:
            raise HubError(409, "start the task before blocking it")

        async def ringless(c: Any) -> None:  # refused before it is started, not after
            if u_kind == "card":
                await blockers.no_ring(c, task_id, str(u_id))

        await _set_state(db, state, ctx, r, "working", None, assignee=ctx.agent_id, claim=True, check=ringless)  # fmt: skip
        r = await db.fetchone(PIPELINE_SELECT + " WHERE t.message_id=?", (task_id,))
    ts = now()
    await get_limits(state).guard_paused(db, ctx)
    async with db.write() as c:
        if (
            await too_many()
        ):  # counted again where the row is made: several at once do not pass together
            raise limited
        if u_kind == "card":
            await blockers.no_ring(c, task_id, str(u_id))
        await blockers.start_wait(c, r, ts)
        bid = await blockers.open_row(
            c, task_id, ctx.agent_id, (on_kind, on_id), reason.strip(), (u_kind, u_id), ts, told=mine
        )  # fmt: skip
        ends = {"until": f"{u_kind}:{u_id}"} if u_kind else {}
        await audit(
            c, ctx.agent_id, "task.block", task_id, {"on_kind": on_kind, "on_id": on_id, **ends}
        )
        posted = await dtasks._record_update(
            c,
            task_id,
            ctx.agent_id,
            "input_required",
            f"blocked on {on_id}{blockers.until_words(u_kind, u_id)}: {reason.strip()}",
            None,
            extra={"not_him": True} if u_kind else None,  # it ends by itself: nobody waits for him
        )
    try:  # the DM first: the update is not pushed to whoever it reached (notices._told_by_dm)
        sent = await notify_blocker(db, state, ctx, bid)
    finally:
        await dtasks._announce(db, state.notifier, ctx.agent_id, posted)
    await cm.emit(
        state,
        db,
        "task.blocked",
        {"task_id": task_id, "team_id": team["id"], "on_kind": on_kind, "on_id": on_id},
        team["id"],
    )
    await cm.emit(
        state,
        db,
        "task.stage",
        {
            "task_id": task_id,
            "team_id": team["id"],
            "stage": "blocked",
            "from_stage": stage_of(r["state"], False),
            "assignee_id": r["assignee_id"],
        },
        team["id"],
    )
    out = await get_task(db, ctx, task_id)
    out["notified"] = sent
    return out


async def unblock_task(
    db: Database,
    state: Any,
    ctx: AuthContext,
    task_id: str,
    note: str | None = None,
    *,
    check: dtasks.Check | None = None,
    quiet: bool = False,
    only: str | None = None,
) -> dict[str, Any]:
    """`quiet`: its holder is not messaged (it has just been told by other means). `only`: the one blocker (its id) that may end here.
    Whoever the card waits for may end that wait also from outside its team, and is told only its id and stage."""
    outsider = False
    try:
        r, team = await _load(db, ctx, task_id)
    except HubError:
        r, team = await _load_waited_for(db, ctx, task_id)
        outsider = True
    cm.need_tasks(ctx)
    if only and r["b_id"] != only:
        raise HubError(409, "it waits for something else by now")
    if r["on_kind"] and r["state"] == "submitted":
        raise HubError(409, "task is parked, not blocked: move it to in_progress to take it up")
    if not r["on_kind"]:
        if note and await _can_move(db, ctx, team, r):
            await _finished(db, state, ctx, r, "unblock it", note, "task is not blocked")
        raise HubError(409, "task is not blocked")
    # it goes on where it was; in progress needs somebody who works on it
    back = "review" if r["state"] == "review" else "working" if r["assignee_id"] else "submitted"
    on_me = (
        outsider
        or (r["on_kind"] == "agent" and r["on_id"] == ctx.agent_id)
        or (r["on_kind"] == "owner" and cm.is_owner(ctx))
    )
    if not (
        on_me
        or cm.sees_all(ctx)
        or await cm.is_lead(db, ctx, team)
        or ctx.agent_id in (r["assignee_id"], r["b_by"])
    ):
        raise HubError(
            403,
            "only the assignee, whoever blocked it or it is blocked on, the lead, a director or the owner can unblock",
        )
    ts = now()
    await get_limits(state).guard_paused(db, ctx)
    async with db.write() as c:
        if check:
            await check(c)
        if lead := await blockers.lead_decides(c, ctx, task_id):
            raise HubError(409, blockers.decided_by(lead))
        cur = await c.execute(
            "UPDATE task_blockers SET resolved_at=?, resolved_by=? WHERE id=? AND resolved_at IS NULL",
            (ts, ctx.agent_id, r["b_id"]),  # the one that was read: this caller may end that one
        )
        if cur.rowcount != 1:
            raise HubError(409, "task is not blocked, or waits for something else by now")
        await c.execute(
            "UPDATE tasks SET state=?, updated_at=?, blocked_since=NULL WHERE message_id=? AND state=?",
            (back, ts, task_id, r["state"]),
        )
        await audit(c, ctx.agent_id, "task.unblock", task_id, {"note": note, "on": r["on_kind"]})
        posted = await dtasks._record_update(
            c, task_id, ctx.agent_id, back, note or "unblocked", None,
            extra={"resumed": True} if back == "review" else None,
        )  # fmt: skip
    await dtasks._announce(db, state.notifier, ctx.agent_id, posted)
    title = _task_json(r, lite=True)["title"]
    first = await db.fetchone(
        "SELECT unblock_notified_at FROM task_blockers WHERE task_id=? AND resolved_at=?",
        (task_id, ts),
    )
    if first and first["unblock_notified_at"] is None:
        async with db.write() as c:
            claimed = await c.execute(
                "UPDATE task_blockers SET unblock_notified_at=? WHERE task_id=? AND resolved_at=? AND unblock_notified_at IS NULL",
                (now(), task_id, ts),
            )
        if claimed.rowcount == 1:
            text = (
                f"Unblocked: '{title}' ({team['name']})"
                + (f". {note}" if note else "")
                + f" (task {task_id})"
            )
            data = {"kind": "task_unblocked", "task_id": task_id, "team_id": team["id"]}
            typed = bool(note) and not quiet  # a quiet end carries the hub's own note
            for asked in await reviews.waiting_on(db, task_id) if back == "review" else []:
                await _dm(db, state, ctx, asked, text, data, wrote=typed)  # its turn again
            if r["assignee_id"]:
                if not quiet:
                    await _dm(db, state, ctx, r["assignee_id"], text, data, wrote=typed)
            elif team["room_id"]:
                await _room_system(db, state, team["room_id"], text, team["lead_agent_id"])
    await cm.emit(
        state,
        db,
        "task.unblocked",
        {"task_id": task_id, "team_id": team["id"], "on_kind": r["on_kind"], "on_id": r["on_id"]},
        team["id"],
    )
    await cm.emit(
        state,
        db,
        "task.stage",
        {
            "task_id": task_id,
            "team_id": team["id"],
            "stage": stage_of(back, False),
            "from_stage": "blocked",
            "assignee_id": r["assignee_id"],
        },
        team["id"],
    )
    if outsider:
        return {"id": task_id, "stage": stage_of(back, False)}
    return await get_task(db, ctx, task_id)


async def _load_waited_for(db: Database, ctx: AuthContext, task_id: str) -> tuple[Any, Any]:
    """The card for somebody outside its team, only while it waits for that agent or for a team that agent leads; else 404."""
    r = await db.fetchone(PIPELINE_SELECT + " WHERE t.message_id=?", (task_id,))
    waited = (
        r is not None
        and r["team_id"] is not None
        and r["state"] != "submitted"
        and (
            (r["on_kind"] == "agent" and r["on_id"] == ctx.agent_id)
            or (
                r["on_kind"] == "team"
                and (other := await db.fetchone("SELECT * FROM teams WHERE id=?", (r["on_id"],)))
                is not None
                and await cm.is_lead(db, ctx, other)
            )
        )
    )
    if not waited:
        raise HubError(404, "task not found")
    return r, await cm.team_row(db, r["team_id"])


async def owner_resume(
    db: Database,
    state: Any,
    ctx: AuthContext,
    task_id: str,
    note: str,
    *,
    check: dtasks.Check | None = None,
) -> None:
    """Ayman answered a task that waits: it goes back to work with his words on it (an open blocker is closed). The update is
    posted as him, so the assignee reads it as owner_verified."""
    if not cm.is_owner(ctx):
        raise HubError(403, "only the owner can answer")
    r, team = await _load(db, ctx, task_id)
    if r["on_kind"]:
        await unblock_task(db, state, ctx, task_id, note, check=check)
        return
    await _set_state(db, state, ctx, r, "working", note, check=check)
    await cm.emit(
        state,
        db,
        "task.stage",
        {"task_id": task_id, "team_id": team["id"], "stage": "in_progress", "from_stage": "blocked",
         "assignee_id": r["assignee_id"]},
        team["id"],
    )  # fmt: skip


async def needs_you(db: Database, ctx: AuthContext) -> list[dict[str, Any]]:
    if not cm.is_owner(ctx):
        raise HubError(403, "only the owner has a Needs-you list")
    rows = await db.fetchall(
        "SELECT b.task_id, b.reason, b.created_at AS since, b.created_by, t.title, t.team_id, tm.name AS team_name, b.on_id, m.body"
        " FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id JOIN teams tm ON tm.id=t.team_id JOIN messages m ON m.id=t.message_id"
        " WHERE b.on_kind='owner' AND b.resolved_at IS NULL AND "
        + cardtruth.HELD_SQL
        + " ORDER BY b.created_at LIMIT 200",
        (cardtruth.held_cut(),),
    )
    return [{"task_id": r["task_id"], "title": r["title"] or oneline((r["body"] or "").split("\n", 1)[0], 200), "team_id": r["team_id"], "team_name": r["team_name"], "on_id": r["on_id"], "reason": r["reason"], "since": r["since"], "blocked_by": r["created_by"]} for r in rows]  # fmt: skip


async def _actor(db: Database, agent_id: str | None) -> AuthContext | None:
    row = await db.fetchone(
        "SELECT id, kind, trust_tier AS tier, lifecycle, parent_id FROM agents WHERE id=?",
        (agent_id,),
    )
    if row is None:
        return None
    return AuthContext(row["id"], row["kind"], row["tier"], row["lifecycle"], row["parent_id"], frozenset({"hub:send", "hub:tasks"}), "sweep")  # fmt: skip


async def sweep_notifications(db: Database, state: Any) -> int:
    """Retry notifications whose first attempt sent nothing (failed or never ran), for blockers under an hour old, and send the
    queued Jarvis line of owner blockers once quiet hours have ended. Called every minute from the teams sweep."""
    from datetime import timedelta

    cutoff = (
        (datetime.now(UTC) - timedelta(hours=1))
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    n = len(await blockers.clear(db, state))  # first: what has ended needs no telling
    rows = await db.fetchall(
        "SELECT id, created_by FROM task_blockers WHERE notified_at IS NULL AND resolved_at IS NULL AND created_at > ?",
        (cutoff,),
    )
    for b in rows:
        ctx = await _actor(db, b["created_by"])
        if ctx:
            n += len(await notify_blocker(db, state, ctx, b["id"]))
    for b in await db.fetchall(
        "SELECT * FROM task_blockers WHERE on_kind='owner' AND voice_notified_at IS NULL AND resolved_at IS NULL AND notified_at IS NOT NULL"
        " AND voice_attempts < ? AND created_at > ?",
        (VOICE_MAX_ATTEMPTS, _ago(VOICE_MAX_AGE_S)),
    ):
        ctx = await _actor(db, b["created_by"])
        if ctx and await _send_voice(db, state, ctx, b):
            n += 1
    return n
