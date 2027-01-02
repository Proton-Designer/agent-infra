"""WORK-PROJECTS W2: a task added to a project, and a task's project and deadline changed. A project IS a `goals` row.

Where a task goes: a project with a team, into that team's pipeline (nobody chosen: its lead); a project of agents, to the chosen
one or the first who can be given work; a project nobody owns, stored with nobody until an owner is set (`hand_waiting`); no
project, to the chosen agent or to him. Teams keep their own rules (hub/teams/pipeline.py).

An agent reads and works a task only in the room or DM it was posted to, so a card that goes to another team, or a waiting one
that gets an owner, is posted again there and the old card is canceled."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import tasks as dtasks
from hub.limits import get_limits
from hub.messages import attachments as atts
from hub.messages.attention import _name  # `name (id)`, hub/agents/label.py
from hub.rooms import service as rooms
from hub.rooms.errors import HubError
from hub.teams import assignable, directives, pipeline, reviews
from hub.teams import common as cm

Also = Callable[[Any, str], Awaitable[None]]  # writes that stand or fall with a new card (its id)

OWNER = "ayman"
DONE_WHEN_MAX = 300
_ENDED = ("completed", "failed", "canceled")


async def _project(db: Database, ctx: AuthContext, project_id: str) -> Any:
    g = await db.fetchone("SELECT * FROM goals WHERE id=? AND archived_at IS NULL", (project_id,))
    if g is None or not await directives._can_see(db, ctx, g["id"], g["team_id"]):  # noqa: SLF001
        raise HubError(404, "that project is not there any more")
    if g["status"] in ("done", "dropped"):
        raise HubError(409, f"the project is {g['status']}")
    return g


async def _owners(db: Database, goal: Any) -> tuple[str | None, list[str]]:
    """(the team that works it, or None; else the agents named as its owners, in the order named)."""
    rows = await db.fetchall(
        "SELECT agent_id, team_id FROM goal_assignees WHERE goal_id=? ORDER BY rowid", (goal["id"],)
    )
    for team_id in filter(None, [goal["team_id"], *(r["team_id"] for r in rows)]):
        if await db.fetchone("SELECT 1 FROM teams WHERE id=? AND status!='archived'", (team_id,)):
            return team_id, []
    return None, [r["agent_id"] for r in rows if r["agent_id"]]


async def _exists(db: Database, agent_id: str) -> bool:
    """A team made in the console has seats before it has agents: a card cannot be given to one that is not there yet."""
    r = await db.fetchone("SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,))
    return r is not None


async def _agent(db: Database, agent_id: str) -> str:
    if agent_id != OWNER and not await assignable.is_assignable(db, agent_id):
        raise HubError(422, f"{agent_id} cannot be given work")
    return agent_id


def shorten(title: str, details: str = "") -> tuple[str, str]:
    """A sentence is a fine thing to type: its start, cut at a word, is the title, and the whole of it then opens the details.
    Pasted line breaks and tabs become spaces (the title rule itself, cm.check_title, stays as it is)."""
    whole = " ".join(title.split())
    if len(whole) <= cm.TITLE_MAX:
        return whole, details.strip()
    cut = whole[: cm.TITLE_MAX - 1]  # room for the cut mark
    if " " in cut[20:]:
        cut = cut[: cut.rindex(" ")]
    return cut.rstrip(" ,;:.") + "…", "\n\n".join(x for x in (whole, details.strip()) if x)


def _answer(
    task_id: str,
    project_id: str | None,
    due_at: str | None,
    team_id: str | None,
    who: str | None,
    note: str,
) -> dict[str, Any]:
    return {
        "id": task_id,
        "project_id": project_id,
        "due_at": due_at,
        "team_id": team_id,
        "assignee_id": who,
        "note": note,
    }


async def _post(
    db: Database, state: Any, ctx: AuthContext, to: str | None, title: str, spec: str,
    priority: str | None, due_at: str | None, project_id: str | None, attach: atts.Attach | None,
    also: Also | None,
) -> str:  # fmt: skip
    """A task of no team: a DM to whoever it is for; his own, and one that waits for an owner, in his DM with the hub."""
    from hub.messages import service as messages

    other = to if to and to != ctx.agent_id else None
    files = None
    if attach:
        files = await attach(
            (await rooms.ensure_dm(db, ctx, other or "system", get_limits(state)))["id"]
        )

    async def stored(
        c: Any, task_id: str
    ) -> None:  # one write: nobody sees the task before it has its holder
        await c.execute(
            "UPDATE tasks SET title=?, priority=COALESCE(?, priority), due_at=?, goal_id=?, assignee_id=? WHERE message_id=?",
            (title, priority, due_at, project_id, to, task_id),
        )
        await audit(c, ctx.agent_id, "task.add", task_id, {"project": project_id, "assignee": to})
        if also:
            await also(c, task_id)

    try:
        sent = await messages.send_dm(
            db, ctx, other or "system", f"{title}\n\n{spec}" if spec else title, kind="task", task=True,
            data={"task": {"title": title, "spec": spec or title, "inputs": []}},
            mentions=[other] if other else None, limits=get_limits(state), attachments=files, stored=stored,
        )  # fmt: skip
    except BaseException:
        await atts.drop_unsent(db, state.settings, ctx, files)
        raise
    await messages.notify_committed(state, db, sent, ctx.agent_id)
    return sent["id"]


async def _cannot_open(db: Database, state: Any, ctx: AuthContext, task_id: str) -> str:
    r = await db.fetchone("SELECT room_id FROM messages WHERE id=?", (task_id,))
    left = (
        await atts.who_cannot_open(
            db, state, {"id": task_id, "room_id": r["room_id"]}, ctx.agent_id
        )
        if r
        else []
    )
    return "".join(f" Cannot open {x['file']}: {', '.join(x['agents'][:3])}." for x in left[:3])


async def add_project_task(
    db: Database,
    state: Any,
    ctx: AuthContext,
    project_id: str | None,
    title: str,
    details: str = "",
    assignee: str | None = None,
    priority: str | None = None,
    due_at: str | None = None,
    done_when: str = "",
    reviewer: str | None = None,
    attach: atts.Attach | None = None,
    after: str | None = None,
    also: Also | None = None,
) -> dict[str, Any]:
    cm.need_tasks(ctx)
    title = cm.check_title(title).strip()
    details, done_when = details.strip(), done_when.strip()
    if len(done_when) > DONE_WHEN_MAX:
        raise HubError(422, f"done when is at most {DONE_WHEN_MAX} characters")
    spec = "\n\n".join(x for x in (details, f"Done when: {done_when}" if done_when else "") if x)
    if len(spec) > 15000:
        raise HubError(422, "details are at most 15000 characters")
    if priority is not None and priority not in cm.PRIORITIES:
        raise HubError(422, f"priority one of {cm.PRIORITIES}")
    due_at = cm.due(due_at or None)
    assignee, reviewer = assignee or None, reviewer or None
    goal = await _project(db, ctx, project_id) if project_id else None
    team_id, owners = await _owners(db, goal) if goal else (None, [])
    team = await cm.visible_team(db, ctx, team_id) if team_id else None
    note = ""
    outsider = bool(
        assignee
        and (
            (team and not await cm.member_of(db, team["id"], assignee))
            or (goal and not team and assignee not in owners)
        )
    )
    if outsider and not cm.is_owner(ctx):
        raise HubError(422, f"{assignee} is not on this project")
    if after and not (team and not outsider):
        raise HubError(
            422, "only a team's task can start after another task: choose a team's project"
        )
    if team and not outsider:
        lead = team["lead_agent_id"]
        if assignee and not await _exists(db, assignee):
            raise HubError(422, f"{assignee} is not set up yet")
        who = assignee or (lead if lead and await _exists(db, lead) else None)
        if reviewer and reviewer != who and reviews.truth.ON:  # refused before anything is added
            await reviews.check_reviewer(db, team["id"], who, reviewer)
        out = await pipeline.add_task(
            db, state, ctx, team["id"], title, spec, assignee=who, directive_id=project_id, priority=priority, due_at=due_at, attach=attach, after=after, also=also,
        )  # fmt: skip
        task_id = out["id"]
        note = "Nobody has it yet."
        if who:
            note = (
                f"{await _name(db, who)} has it."
                if assignee
                else f"The {team['name']} lead has it."
            )
    else:
        who = await _agent(db, assignee) if assignee else None
        if who is None and goal is not None:
            for agent_id in owners:
                if await assignable.is_assignable(db, agent_id):
                    who = agent_id
                    break
        if who is None and goal is None:
            who = OWNER
        task_id = await _post(
            db, state, ctx, who, title, spec, priority, due_at, project_id, attach, also
        )
        note = (
            "It waits for an owner."
            if who is None
            else "It's yours."
            if who == ctx.agent_id
            else f"{await _name(db, who)} has it."
        )
    if reviewer and reviewer != who:
        if team and not outsider and reviews.truth.ON:
            await reviews.request(db, ctx, task_id, reviewer, again=False)
        else:
            note += " Nobody was named to check it: only a team's card has a checker."
    if attach:
        note += await _cannot_open(db, state, ctx, task_id)
    return _answer(
        task_id, project_id, due_at, team["id"] if team and not outsider else None, who, note
    )


async def _task(db: Database, ctx: AuthContext, task_id: str) -> Any:
    """The task, for someone who may change it: him, the team's lead or a director, its holder, whoever posted it."""
    r = await db.fetchone(
        "SELECT t.state, t.team_id, t.goal_id, t.assignee_id, t.due_at, t.title, t.priority, t.claimed_at, m.sender_id, m.data, m.body"
        " FROM tasks t JOIN messages m ON m.id=t.message_id WHERE t.message_id=?",
        (task_id,),
    )
    if r is None:
        raise HubError(404, "task not found")
    mine = ctx.agent_id in (r["assignee_id"], r["sender_id"])
    team = await cm.visible_team(db, ctx, r["team_id"]) if r["team_id"] else None
    lead = bool(team) and await cm.is_lead(db, ctx, team)
    if not (cm.sees_all(ctx) or lead or mine):
        raise HubError(404, "task not found")
    cm.need_tasks(ctx)
    return r


async def set_task_due(
    db: Database, state: Any, ctx: AuthContext, task_id: str, due_at: str | None
) -> dict[str, Any]:
    r = await _task(db, ctx, task_id)
    due_at = cm.due(due_at or None)
    async with db.write() as c:
        cur = await c.execute(
            f"UPDATE tasks SET due_at=?, updated_at=? WHERE message_id=? AND state NOT IN {_ENDED}",  # noqa: S608
            (due_at, now(), task_id),
        )
        if cur.rowcount != 1:
            raise HubError(409, "that task is finished")
        await audit(c, ctx.agent_id, "task.due", task_id, {"from": r["due_at"], "to": due_at})
    await _changed(db, state, task_id, r["team_id"])
    return _answer(task_id, r["goal_id"], due_at, r["team_id"], r["assignee_id"], "")


async def _changed(db: Database, state: Any, task_id: str, team_id: str | None) -> None:
    if team_id:
        await cm.emit(state, db, "task.stage", {"task_id": task_id, "team_id": team_id}, team_id)


async def set_task_project(
    db: Database, state: Any, ctx: AuthContext, task_id: str, project_id: str | None
) -> dict[str, Any]:
    """The card stays itself unless somebody new must be able to work on it (another team, or an owner for a task that waited):
    then it is posted again in their room, and the answer's `id` is the new task's."""
    r = await _task(db, ctx, task_id)
    goal = await _project(db, ctx, project_id) if project_id else None
    team_id, owners = await _owners(db, goal) if goal else (None, [])
    if team_id and team_id != r["team_id"]:  # a hand-over, by the rules of reassign
        source = await cm.visible_team(db, ctx, r["team_id"]) if r["team_id"] else None
        if not (cm.sees_all(ctx) or (source and await cm.is_lead(db, ctx, source))):
            raise HubError(403, "only the team lead or the owner moves a card to another team")
        team = await cm.visible_team(db, ctx, team_id)
        await get_limits(state).guard_paused(db, ctx)
        old = r["assignee_id"]
        keeps = old if old and await cm.member_of(db, team["id"], old) else None
        out, dropped = await _repost(db, state, ctx, task_id, r, project_id, keeps)
        who = out["assignee_id"]
        note = f"Moved to the {team['name']} team" + (
            f"; {await _name(db, who)} has it." if who else "."
        )
        return {**out, "note": f"{note} {dropped}".strip()}
    if owners and not r["team_id"] and not r["assignee_id"] and r["state"] == "submitted":
        out, dropped = await _repost(db, state, ctx, task_id, r, project_id, None)
        return {**out, "note": f"{out['note']} {dropped}".strip()}
    async with db.write() as c:
        cur = await c.execute(
            f"UPDATE tasks SET goal_id=?, updated_at=? WHERE message_id=? AND state NOT IN {_ENDED}",  # noqa: S608
            (project_id, now(), task_id),
        )
        if cur.rowcount != 1:
            raise HubError(409, "that task is finished")
        await audit(
            c, ctx.agent_id, "task.project", task_id, {"from": r["goal_id"], "to": project_id}
        )
    await _changed(db, state, task_id, r["team_id"])
    return _answer(task_id, project_id, r["due_at"], r["team_id"], r["assignee_id"], "")


async def set_task_holder(
    db: Database, state: Any, ctx: AuthContext, task_id: str, agent_id: str
) -> dict[str, Any]:
    """Give a task to somebody else (`ayman` too). A member of the card's team already sees it: the pipeline's reassign, the same
    card. Anybody else gets it posted again where they can work on it, so the answer's `id` may be a new task's."""
    r = await _task(db, ctx, task_id)
    if r["state"] in _ENDED:
        raise HubError(409, "that task is finished")
    note = ""
    if agent_id != r["assignee_id"]:
        if r["team_id"] and await cm.member_of(db, r["team_id"], agent_id):
            await pipeline.reassign(db, state, ctx, task_id, agent_id)
        else:
            if r["team_id"] and not cm.sees_all(ctx):
                team = await cm.visible_team(db, ctx, r["team_id"])
                if not await cm.is_lead(db, ctx, team):
                    raise HubError(403, "only the team lead or the owner reassigns a card")
            await get_limits(state).guard_paused(db, ctx)
            out, dropped = await _repost(db, state, ctx, task_id, r, r["goal_id"], agent_id)
            mine = agent_id == ctx.agent_id
            note = "It's yours." if mine else f"{await _name(db, agent_id)} has it."
            return {**out, "note": f"{note} {dropped}".strip()}
        note = f"{await _name(db, agent_id)} has it."
    return _answer(task_id, r["goal_id"], r["due_at"], r["team_id"], agent_id, note)


async def _repost(
    db: Database,
    state: Any,
    ctx: AuthContext,
    task_id: str,
    r: Any,
    project_id: str | None,
    assignee: str | None,
) -> tuple[dict[str, Any], str]:
    """A card is read, claimed and worked in the room it was posted in: for new hands it is cancelled and posted again there.
    Both in one write: whatever fails, or if the hub stops in between, there is exactly one open card. What fails after that write
    is no error: the card has moved, so the rest is still done, and the second answer says what did not work."""
    if r["state"] not in ("submitted", "working"):
        raise HubError(409, "it is waiting on a review or an answer: finish that first")
    if await db.fetchone(
        "SELECT 1 FROM tasks WHERE parent_id=? UNION ALL SELECT 1 FROM tasks WHERE message_id=? AND parent_id IS NOT NULL",
        (task_id, task_id),
    ):
        raise HubError(409, "it is part of a larger card: move that one")
    spec = str(((json.loads(r["data"] or "{}")).get("task") or {}).get("spec") or "")
    words = r["title"] or spec or str(r["body"] or "")
    title, spec = shorten(words, "" if spec == r["title"] else spec)
    was = (r["state"], r["assignee_id"])
    checkers = [x["reviewer_id"] for x in await reviews.named(db, task_id)]
    has_files = await db.fetchone(
        "SELECT 1 FROM attachments WHERE message_id=? LIMIT 1", (task_id,)
    )
    attach = atts.copies(db, state.settings, ctx, task_id) if has_files else None  # they go with it
    told: list[dict[str, Any]] = []
    now_id = ""

    async def hand_over(c: Any, new_id: str) -> None:
        line = await _cancel_in(c, ctx, task_id, "moved: posted again for its new holder", was=was)
        if line is None:
            raise HubError(409, "that task changed meanwhile; look again")
        nonlocal now_id
        told.append(line)
        now_id = new_id
        await audit(
            c,
            ctx.agent_id,
            "task.project",
            task_id,
            {"from": r["goal_id"], "to": project_id, "now": new_id},
        )

    missed: list[str] = []
    try:
        out = await add_project_task(
            db, state, ctx, project_id, title, spec, assignee=assignee, priority=r["priority"], due_at=r["due_at"], attach=attach, also=hand_over,
        )  # fmt: skip
    except Exception:
        new = await _moved(db, now_id)
        if new is None:  # nothing was written: the old card is as it was
            raise
        cm.log.exception("a card moved, then something failed", extra={"task": now_id})
        who = new["assignee_id"]
        out = _answer(now_id, new["goal_id"], new["due_at"], new["team_id"], who, "")
        # it may have been rung already: told twice is better than not at all
        if who and who != ctx.agent_id:
            words, data = f"Yours now: {title} (task {now_id})", {"kind": "task", "task_id": now_id}
            if not await pipeline._dm(db, state, ctx, who, words, data):  # noqa: SLF001
                missed.append(f"{who} could not be told")
        if not missed:
            missed.append("the hub had an error right after it")

    async def then(what: str, step: Awaitable[Any]) -> Any:
        try:
            return await step
        except Exception:
            cm.log.exception("after a card moved", extra={"task": out["id"], "step": what})
            missed.append(what)
            return None

    await then(
        "its old room was not told",
        dtasks._announce(db, state.notifier, ctx.agent_id, told[0]),  # noqa: SLF001
    )
    dropped = ""
    if checkers:
        names = ", ".join(checkers)
        dropped = await then(
            f"its checker was not carried over ({names})", _keep_checkers(db, ctx, out, checkers)
        )
    old = r["assignee_id"]
    if old and old not in (ctx.agent_id, out["assignee_id"]):
        await pipeline._dm(  # noqa: SLF001
            db, state, ctx, old, f"No longer yours, moved: {r['title']} (task {task_id}, now {out['id']})",
            {"kind": "task_canceled", "task_id": task_id},
        )  # fmt: skip
    await then("open pages may show it late", _changed(db, state, task_id, r["team_id"]))
    if missed:
        dropped = f"{dropped or ''} It moved, but {'; '.join(missed)}.".strip()
    return out, dropped


async def _moved(db: Database, new_id: str) -> Any:
    """The card as it stands in its new place, or None: the write that moves it was not kept."""
    if not new_id:
        return None
    return await db.fetchone(
        "SELECT goal_id, due_at, team_id, assignee_id FROM tasks WHERE message_id=?", (new_id,)
    )


async def _keep_checkers(
    db: Database, ctx: AuthContext, out: dict[str, Any], checkers: list[str]
) -> str:
    """Name the old card's reviewers on the new one, where the new team still allows it. Never an error: the task has moved."""
    kept: list[str] = []
    for who in checkers:
        try:
            if not (out["team_id"] and reviews.truth.ON):
                break
            await reviews.check_reviewer(db, out["team_id"], out["assignee_id"], who)
            await reviews.request(
                db, ctx, out["id"], *([who] if not kept else [kept[0], who]), again=False
            )
            kept.append(who)
        except HubError:
            continue
        except Exception:  # the card has moved: the answer names who was not carried over
            cm.log.exception("checker not carried over", extra={"task": out["id"]})
            continue
    dropped = [await _name(db, who) for who in checkers if who not in kept]
    return f"Its checker was dropped: {', '.join(dropped)}." if dropped else ""


async def _cancel(db: Database, ctx: AuthContext, task_id: str, why: str, state: Any) -> bool:
    async with db.write() as c:
        posted = await _cancel_in(c, ctx, task_id, why)
    if posted is None:
        return False
    await dtasks._announce(db, state.notifier, ctx.agent_id, posted)  # noqa: SLF001
    return True


async def _cancel_in(
    c: Any, ctx: AuthContext, task_id: str, why: str, *, was: tuple[str, str | None] | None = None
) -> dict[str, Any] | None:
    """Cancel a task in the caller's write, only as it is expected to be: nobody has started it, or `was`: exactly that state
    and holder. None: it is not so. Otherwise the line in its room, to announce after the write."""
    where = "state=? AND assignee_id IS ?" if was else "state='submitted' AND claimed_at IS NULL"
    if was:  # a card that became part of a larger one meanwhile stays
        where += " AND parent_id IS NULL AND NOT EXISTS (SELECT 1 FROM tasks c WHERE c.parent_id=tasks.message_id)"
    cur = await c.execute(
        f"UPDATE tasks SET state='canceled', updated_at=? WHERE message_id=? AND {where}",  # noqa: S608
        (now(), task_id, *(was or ())),
    )
    if cur.rowcount != 1:
        return None
    await audit(
        c,
        ctx.agent_id,
        "task.stage",
        task_id,
        {"from": was[0] if was else "submitted", "to": "canceled", "note": why},
    )
    return await dtasks._record_update(c, task_id, ctx.agent_id, "canceled", why, None)  # noqa: SLF001


async def undo_add(db: Database, state: Any, ctx: AuthContext, task_id: str) -> None:
    """Undo of "Added to X": only while nobody has started it."""
    r = await _task(db, ctx, task_id)
    if not await _cancel(db, ctx, task_id, "undone by whoever added it", state):
        raise HubError(409, "it has been started: it cannot be undone")
    await atts.discard(db, state.settings, ctx, task_id)
    if r["assignee_id"] and r["assignee_id"] != ctx.agent_id:
        await pipeline._dm(  # noqa: SLF001
            db, state, ctx, r["assignee_id"], f"Never mind, taken back: {r['title']} (task {task_id})",
            {"kind": "task_canceled", "task_id": task_id},
        )  # fmt: skip
    await _changed(db, state, task_id, r["team_id"])


async def hand_waiting(db: Database, state: Any, ctx: AuthContext, project_id: str) -> list[str]:
    """An owner was set: the project's tasks that wait with nobody go to them. Returns the new task ids."""
    goal = await db.fetchone(
        "SELECT * FROM goals WHERE id=? AND archived_at IS NULL", (project_id,)
    )
    if goal is None:
        return []
    team_id, owners = await _owners(db, goal)
    if not team_id and not owners:
        return []
    waiting = await db.fetchall(
        "SELECT t.message_id AS id, t.state, t.team_id, t.goal_id, t.assignee_id, t.title, t.priority, t.due_at, m.data, m.body FROM tasks t JOIN messages m ON m.id=t.message_id"
        " WHERE t.goal_id=? AND t.team_id IS NULL AND t.assignee_id IS NULL AND t.state='submitted' ORDER BY m.seq",
        (project_id,),
    )
    handed: list[str] = []
    for t in waiting:
        # posted once: two owners set at the same moment cancel it once
        try:
            out, _ = await _repost(db, state, ctx, t["id"], t, project_id, None)
        except Exception:  # still waiting, or taken by the other caller
            cm.log.warning("waiting task not handed over", extra={"task": t["id"]}, exc_info=True)
            continue
        handed.append(out["id"])
    return handed
