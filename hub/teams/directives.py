# pyright: reportOptionalSubscript=false

"""Directives = rows of `goals` extended (docs/80-agent-teams-api.md §3)."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.gates import directive_fields
from hub.messages import roles
from hub.rooms.errors import HubError
from hub.teams import assignable, delivery, directive_files, reports
from hub.teams import common as cm

STATUSES = ("active", "paused", "done", "dropped")
FILTERS = ("active", "completed", "archived", "all")
_UNSET: Any = object()


def _need_write(ctx: AuthContext) -> None:
    if not cm.sees_all(ctx) and not cm.is_director(ctx):
        raise HubError(403, "missing scope hub:directives")


def _where_filter(f: str) -> str:
    return {
        "active": "g.archived_at IS NULL AND g.status IN ('active','paused')",
        "completed": "g.archived_at IS NULL AND g.status='done'",
        "archived": "(g.archived_at IS NOT NULL OR g.status='dropped')",
        "all": "1=1",
    }[f]


async def _assignees(db: Database, gid: str) -> list[dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT agent_id, team_id FROM goal_assignees WHERE goal_id=? ORDER BY rowid", (gid,)
    )
    return [
        {"kind": "agent", "agent_id": r["agent_id"]}
        if r["agent_id"]
        else {"kind": "team", "team_id": r["team_id"]}
        for r in rows
    ]


async def _progress(db: Database, gid: str) -> dict[str, int]:
    r = await db.fetchone(
        "SELECT SUM(state='completed') AS done, SUM(state!='canceled') AS total FROM tasks WHERE goal_id=?",
        (gid,),
    )
    return {"done": r["done"] or 0, "total": r["total"] or 0}


async def _json(db: Database, r: Any) -> dict[str, Any]:
    due = cm.due_kept(r["due_at"])
    overdue = 0
    if due and r["status"] in ("active", "paused") and not r["archived_at"]:
        d = datetime.fromisoformat(due.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        secs = (datetime.now(UTC) - d).total_seconds()
        overdue = int(secs // 86400) + 1 if secs > 0 else 0
    return {
        "id": r["id"], "title": r["title"], "definition_of_done": r["definition_of_done"], "details": r["details"],
        "due_at": due, "status": r["status"], "archived": r["archived_at"] is not None, "archived_at": r["archived_at"],
        "rank": r["rank"], "team_id": r["team_id"], "assignees": await _assignees(db, r["id"]),
        "waiting_for": await roles.waiting_for(db, r["id"]),  # W2-2: roles with no holder yet
        "created_by": r["created_by"] or r["owner_id"], "created_at": r["created_at"], "updated_at": r["updated_at"],
        "overdue_days": overdue, "progress": await _progress(db, r["id"]), "version": r["version"],
    }  # fmt: skip


async def _can_see(db: Database, ctx: AuthContext, gid: str, team_id: str | None) -> bool:
    if cm.sees_all(ctx):
        return await cm.sees_team(db, ctx, await cm.team_row(db, team_id) if team_id else None)
    own = await db.fetchone("SELECT 1 FROM goals WHERE id=? AND created_by=?", (gid, ctx.agent_id))
    if own:
        return True
    if team_id and await cm.member_of(db, team_id, ctx.agent_id):
        return True
    if await db.fetchone(
        "SELECT 1 FROM goal_assignees WHERE goal_id=? AND agent_id=?", (gid, ctx.agent_id)
    ):
        return True
    return bool(
        await db.fetchone(
            "SELECT 1 FROM goal_assignees a JOIN team_members m ON m.team_id=a.team_id AND m.removed_at IS NULL"
            " WHERE a.goal_id=? AND m.agent_id=?",
            (gid, ctx.agent_id),
        )
    )


async def list_directives(
    db: Database,
    ctx: AuthContext,
    *,
    team: str | None = None,
    status: str = "active",
    assignee: str | None = None,
    limit: int = 100,
) -> dict[str, Any]:
    if status not in FILTERS:
        raise HubError(422, f"status one of {FILTERS}")
    base = "FROM goals g WHERE (g.team_id IS NOT NULL OR g.definition_of_done IS NOT NULL OR EXISTS (SELECT 1 FROM goal_assignees x WHERE x.goal_id=g.id))"
    args: list[Any] = []
    if team:
        t = await cm.visible_team(db, ctx, team)
        base += " AND (g.team_id=? OR EXISTS (SELECT 1 FROM goal_assignees x WHERE x.goal_id=g.id AND x.team_id=?))"
        args += [t["id"], t["id"]]
    if assignee:
        base += " AND EXISTS (SELECT 1 FROM goal_assignees x WHERE x.goal_id=g.id AND x.agent_id=?)"
        args.append(assignee)
    if cm.host_bound(ctx) and (
        own := await cm.own_machine(db, ctx)
    ):  # a supervisor: its own machine's teams
        base += " AND g.team_id IN (SELECT id FROM teams WHERE host=?)"
        args.append(own)
    elif not cm.sees_all(ctx):
        base += (
            " AND (g.created_by=? OR EXISTS (SELECT 1 FROM goal_assignees x WHERE x.goal_id=g.id AND x.agent_id=?)"
            " OR g.team_id IN (SELECT team_id FROM team_members WHERE agent_id=? AND removed_at IS NULL)"
            " OR EXISTS (SELECT 1 FROM goal_assignees x JOIN team_members m ON m.team_id=x.team_id AND m.removed_at IS NULL"
            " WHERE x.goal_id=g.id AND m.agent_id=?))"
        )
        args += [ctx.agent_id] * 4
    counts = {}
    for f in FILTERS:
        counts[f] = (
            await db.fetchone(f"SELECT COUNT(*) n {base} AND {_where_filter(f)}", tuple(args))
        )["n"]
    rows = await db.fetchall(
        f"SELECT g.* {base} AND {_where_filter(status)} ORDER BY g.rank, g.due_at IS NULL, g.due_at, g.created_at DESC LIMIT ?",
        (*args, max(1, min(limit, 200))),
    )
    return {"directives": [await _json(db, r) for r in rows], "counts": counts}


async def get_directive(db: Database, ctx: AuthContext, did: str) -> dict[str, Any]:
    r = await db.fetchone("SELECT * FROM goals WHERE id=?", (did,))
    if r is None or not await _can_see(db, ctx, did, r["team_id"]):
        raise HubError(404, "directive not found")
    from hub.teams.pipeline import stage_of

    await delivery.opened(db, ctx.agent_id, did)

    tasks = await db.fetchall(
        "SELECT t.message_id, t.title, t.state, t.assignee_id, (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) AS blk"
        " FROM tasks t WHERE t.goal_id=? ORDER BY t.updated_at DESC LIMIT 200",
        (did,),
    )
    hist = await db.fetchall(
        "SELECT at, agent_id AS actor, action, detail FROM audit_log WHERE target=? AND action LIKE 'directive.%' ORDER BY at DESC LIMIT 50",
        (did,),
    )
    return {
        **await _json(db, r),
        "deliveries": await delivery.states(db, did),
        "files": await directive_files.listing(db, did),
        **await reports.of_goal(db, did),
        "written_by": delivery.written_by(r),
        "tasks": [{"id": t["message_id"], "title": t["title"], "stage": stage_of(t["state"], bool(t["blk"])), "assignee_id": t["assignee_id"]} for t in tasks],
        "history": [{"at": h["at"], "actor": h["actor"], "action": h["action"], "detail": cm.loads(h["detail"], {})} for h in hist],
    }  # fmt: skip


async def _may_target(db: Database, ctx: AuthContext, agent_id: str) -> bool:
    """Could this caller give work to this agent by name? The same rules `_resolve_assign` and `_check_targets` apply."""
    if not await assignable.is_assignable(db, agent_id):
        return False
    if cm.sees_all(ctx) and not cm.host_bound(ctx):
        return True
    mine = await db.fetchall(
        "SELECT team_id FROM team_members WHERE agent_id=? AND removed_at IS NULL", (agent_id,)
    )
    return any([await cm.can_write_directive(db, ctx, m["team_id"]) for m in mine])


async def _resolve_assign(
    db: Database, ctx: AuthContext, assign: Any, routed: list[tuple[str, str | None, str]]
) -> tuple[str | None, list[tuple[str | None, str | None]]]:
    if not isinstance(assign, dict) or (("team_id" in assign) == ("agent_ids" in assign)):
        raise HubError(422, "assign must be {team_id} or {agent_ids:[…]}")
    if "team_id" in assign:
        t = await db.fetchone(
            "SELECT id FROM teams WHERE id=? AND status!='archived'", (assign["team_id"],)
        )
        if t is None:
            raise HubError(404, "team not found")
        return t["id"], [(None, t["id"])]
    ids = assign["agent_ids"]
    if not isinstance(ids, list) or not ids or len(ids) > 20:
        raise HubError(422, "agent_ids: 1-20 agents")
    named = []
    for a in ids:  # TASK-242: `reviewer@` becomes one holder that can be given THIS caller's work; none now = it waits (W2-2)
        if isinstance(a, str) and roles.is_address(a):
            routed.append(await roles.pick(db, ctx, a, lambda x: _may_target(db, ctx, x)))
            a = routed[-1][1]
            if a is None:
                continue
        named.append(a)
    ids = named
    for a in ids:
        if not await db.fetchone("SELECT 1 FROM agents WHERE id=? AND revoked_at IS NULL", (a,)):
            raise HubError(404, f"agent {a} not found")
        if not await assignable.is_assignable(db, a):  # F12: one rule with the console's picker
            raise HubError(
                422,
                f"{a} cannot be given work (a service, a person, no hub:tasks, or a temporary session)",
            )
    return None, [(a, None) for a in dict.fromkeys(ids)]


async def _check_targets(
    db: Database,
    ctx: AuthContext,
    team_id: str | None,
    targets: list[tuple[str | None, str | None]],
) -> None:
    """hub:directives alone reaches only teams the caller leads (and agents on them). Same answer as a missing team."""
    if cm.sees_all(ctx) and not cm.host_bound(ctx):
        return
    if team_id is not None:
        if not await cm.can_write_directive(db, ctx, team_id):
            raise HubError(404, "team not found")
        return
    for a, _ in targets:
        mine = await db.fetchall(
            "SELECT team_id FROM team_members WHERE agent_id=? AND removed_at IS NULL", (a,)
        )
        if not any([await cm.can_write_directive(db, ctx, m["team_id"]) for m in mine]):
            raise HubError(404, f"agent {a} not found")


async def _check_goal(db: Database, ctx: AuthContext, r: Any) -> None:
    if await cm.can_write_directive(db, ctx, r["team_id"]):
        return
    raise HubError(404, "directive not found")


async def open_file(
    db: Database, state: Any, ctx: AuthContext, did: str, file_id: str
) -> tuple[dict[str, Any], Any]:
    """Whoever may see the directive may read its files; an unseen directive and a missing file answer the same."""
    r = await db.fetchone("SELECT team_id FROM goals WHERE id=?", (did,))
    if r is None or not await _can_see(db, ctx, did, r["team_id"]):
        raise HubError(404, "file not found")
    return await directive_files.locate(db, state, did, file_id)


def check_text(title: Any, done: Any, details: Any) -> tuple[str, str, str | None]:
    """The words of a new directive, cleaned; HubError 422 names what is wrong."""
    done = cm.clean_text(done) or ""
    details = cm.clean_text(details)
    cm.check_title(title)
    if not (1 <= len(done.strip()) <= 2000):
        raise HubError(422, "definition_of_done must be 1-2000 characters")
    if details is not None and len(details) > 8000:
        raise HubError(422, "details are at most 8000 characters")
    return title, done, details


async def write_new(
    db: Database,
    c: Any,
    ctx: AuthContext,
    title: str,
    definition_of_done: str,
    details: str | None,
    due: str | None,
    rank: int | None,
    team_id: str | None,
    targets: list[tuple[str | None, str | None]],
    routed: Any = (),
    files: Any = (),
) -> str:
    """Write one checked directive inside the caller's write transaction (create_directive, and a new team's first job)."""
    gid, ts = new_id(), now()
    if rank is None:
        m = await db.fetchone(
            "SELECT COALESCE(MAX(rank),0)+1 AS r FROM goals WHERE team_id IS ?", (team_id,)
        )
        assert m is not None  # an aggregate always returns a row
        rank = m["r"]
    await c.execute(
        "INSERT INTO goals(id, title, owner_id, status, target_date, brain_refs, created_at, updated_at, team_id,"
        " definition_of_done, details, rank, created_by, due_at, authors) VALUES (?,?,?,?,?,'[]',?,?,?,?,?,?,?,?,?)",
        (gid, title.strip(), ctx.agent_id, "active", timefmt.ymd(due) if due else None, ts, ts, team_id, definition_of_done.strip(), details, rank, ctx.agent_id, due,
         json.dumps(delivery.stamp(dict(zip(delivery.FIELDS, (title.strip(), definition_of_done.strip(), details, due), strict=True)), ctx.agent_id))),
    )  # fmt: skip
    for a, t in targets:
        await c.execute(
            "INSERT INTO goal_assignees(goal_id, agent_id, team_id) VALUES (?,?,?)", (gid, a, t)
        )
    for role in dict.fromkeys(r for r, holder, _ in routed if holder is None):
        await roles.queue_directive(c, ctx, role, gid)
    await audit(
        c, ctx.agent_id, "directive.create", gid, {"team": team_id, "title": title.strip()[:80]}
    )
    await directive_files.claim(db, c, ctx, gid, files)  # before the message that mentions them
    await delivery.queue(db, c, gid, ctx, "content")  # TASK-210: same transaction: never lost
    return gid


async def create_directive(
    db: Database,
    state: Any,
    ctx: AuthContext,
    *,
    title: str,
    definition_of_done: str,
    due_at: str | None = None,
    details: str | None = None,
    rank: int | None = None,
    assign: Any = None,
    file_ids: list[str] | None = None,
) -> dict[str, Any]:
    _need_write(ctx)
    files = directive_files.check_ids(file_ids)
    title, definition_of_done, details = check_text(title, definition_of_done, details)
    due = cm.due(due_at)
    routed: list[tuple[str, str | None, str]] = []
    team_id, targets = await _resolve_assign(db, ctx, assign, routed)
    await _check_targets(db, ctx, team_id, targets)
    warning = ""
    if not cm.is_owner(ctx):  # EVIDENCE-GATES P3: refused before anything is written
        text = f"{definition_of_done}\n{details or ''}"
        warning = await directive_fields.check(db, state.notifier, ctx.agent_id, text)
    for picked in routed:  # only now is it really theirs
        await roles.took(db, ctx, picked)
    async with db.write() as c:
        gid = await write_new(
            db,
            c,
            ctx,
            title,
            definition_of_done,
            details,
            due,
            rank,
            team_id,
            targets,
            routed,
            files,
        )
    await delivery.send_pending(db, state)
    await cm.emit(
        state, db, "directive.updated", {"directive_id": gid, "team_id": team_id}, team_id
    )
    out = await get_directive(db, ctx, gid)
    return {**out, "warning": warning} if warning else out


async def update_directive(
    db: Database,
    state: Any,
    ctx: AuthContext,
    did: str,
    *,
    expect_version: int | None = None,
    **f: Any,
) -> dict[str, Any]:
    _need_write(ctx)
    allowed = {"title", "definition_of_done", "details", "due_at", "status", "rank"}
    if not f or set(f) - allowed:
        raise HubError(422, f"changeable: {sorted(allowed)}")
    sets: dict[str, Any] = {}
    for k, v in f.items():
        if k == "title":
            sets[k] = cm.check_title(v)
        elif k == "definition_of_done":
            v = cm.clean_text(v) if isinstance(v, str) else None
            if not v or len(v) > 2000:
                raise HubError(422, "definition_of_done must be 1-2000 characters")
            sets[k] = v
        elif k == "details":
            v = cm.clean_text(v)
            if v is not None and len(v) > 8000:
                raise HubError(422, "details are at most 8000 characters")
            sets[k] = v
        elif k == "due_at":
            due = cm.due(v)
            sets["due_at"], sets["target_date"] = due, timefmt.ymd(due) if due else None
        elif k == "status":
            if v not in STATUSES:
                raise HubError(422, f"status one of {STATUSES}")
            sets[k] = v
        elif k == "rank":
            if not isinstance(v, int) or isinstance(v, bool) or not (0 <= v <= 100000):
                raise HubError(422, "rank must be a non-negative integer")
            sets[k] = v
    # TASK-210A review M2: the row, what changed, who wrote it and the new version are read and written under ONE write lock: a
    # concurrent edit lands wholly before or wholly after, never underneath
    async with db.write() as c:
        r = await db.fetchone("SELECT * FROM goals WHERE id=?", (did,))
        if r is None:
            raise HubError(404, "directive not found")
        await _check_goal(db, ctx, r)
        # the editor says which version it was looking at; checked under the write lock, so nothing can slip in between
        if expect_version is not None and expect_version != r["version"]:
            raise HubError(
                409,
                "this directive changed since you opened it: reopen it and make your edit again",
            )
        # "changed" is judged on the normal form of both sides; a field sent back unchanged is not written at all, so it keeps its
        # bytes and with them its recorded author
        same = [
            k
            for k in ("title", "definition_of_done", "details")
            if k in sets and cm.clean_text(sets[k]) == cm.clean_text(r[k])
        ]
        for k in same:
            del sets[k]
        changed = [k for k in delivery.FIELDS if k in sets and sets[k] != r[k]]
        status = sets.get("status", r["status"])
        if status == "done" and r["status"] != "done":  # F10: done is accepted, not declared
            if not reports.may_decide(ctx, r):
                raise HubError(
                    403, "done is set by the creator or Ayman accepting a report (report_directive)"
                )
        if "due_at" in sets and sets["due_at"] != r["due_at"]:
            sets["overdue_reminded_at"] = None  # a new date is a new promise
        kind = ""  # rank alone, or nothing really new, tells nobody
        if status != r["status"]:
            kind = "content" if status == "active" else "stop"
        elif changed and status == "active":
            kind = "content"
        if changed or kind:
            authors = cm.loads(r["authors"], {}) | delivery.stamp(
                {k: sets[k] for k in changed}, ctx.agent_id
            )
            sets["authors"], sets["version"] = json.dumps(authors), r["version"] + 1
        cols = "".join(f"{k}=?, " for k in sets)  # keys validated above
        await c.execute(
            f"UPDATE goals SET {cols}updated_at=? WHERE id=?", (*sets.values(), now(), did)
        )
        if status in ("done", "dropped"):
            await roles.drop_directive_waits(c, did, f"the directive is {status}")
        await audit(c, ctx.agent_id, "directive.update", did, {"fields": sorted(sets)})
        if kind:
            await delivery.queue(db, c, did, ctx, kind)
    await delivery.send_pending(db, state)
    await cm.emit(
        state, db, "directive.updated", {"directive_id": did, "team_id": r["team_id"]}, r["team_id"]
    )
    return await get_directive(db, ctx, did)


async def _hand_waiting(db: Database, state: Any, ctx: AuthContext, did: str) -> None:
    """WORK-PROJECTS W2: tasks that waited for this project to have an owner go to them."""
    from hub.teams import project_tasks  # lazy: it reads directives

    await project_tasks.hand_waiting(db, state, ctx, did)


async def assign_waiting(
    db: Database, state: Any, ctx: AuthContext, row: Any, did: str
) -> dict[str, Any] | None:
    """W2-2: the role sweep's turn for a queued directive (the caller holds the role lock). None = it stays queued. A HubError
    is final: the giver may no longer give it, or it is over."""
    if ctx.agent_id != delivery.OWNER:  # what its giver may do NOW, never more than it could then
        a = await db.fetchone("SELECT trust_tier, scopes FROM agents WHERE id=?", (ctx.agent_id,))
        have = frozenset(json.loads(a["scopes"])) if a else frozenset()
        ctx = replace(ctx, tier=a["trust_tier"] if a else ctx.tier, scopes=ctx.scopes & have)
    _need_write(ctx)
    goal = await db.fetchone("SELECT * FROM goals WHERE id=?", (did,))
    if goal is None or goal["archived_at"] or goal["status"] in ("done", "dropped"):
        raise HubError(409, "the directive is over")
    if goal["status"] != "active":
        return None  # paused: it keeps its place
    got = await roles.choose(db, ctx, row["role"], lambda x: _may_target(db, ctx, x))
    if got is None:
        return None
    agent, why = got
    async with db.write() as c:
        # the row and the assignment move together: whoever gets here second finds it already sent
        cur = await c.execute(
            "UPDATE role_messages SET state='sent', decided_at=?, agent_id=?, reason=?, request=NULL"
            " WHERE id=? AND state='queued' AND EXISTS (SELECT 1 FROM goals WHERE id=? AND status='active'"
            " AND archived_at IS NULL)",
            (now(), agent, why, row["id"], did),
        )
        if not cur.rowcount:
            return None
        await c.execute(
            "INSERT INTO goal_assignees(goal_id, agent_id, team_id) SELECT ?,?,NULL WHERE NOT EXISTS"
            " (SELECT 1 FROM goal_assignees WHERE goal_id=? AND agent_id=?)",
            (did, agent, did, agent),
        )
        await c.execute(
            "UPDATE role_holders SET last_assigned_at=? WHERE role=? AND agent_id=?",
            (now(), row["role"], agent),
        )
        await audit(
            c,
            ctx.agent_id,
            "role.assign",
            agent,
            {"role": row["role"], "reason": why, "directive": did},
        )
        await delivery.queue(db, c, did, ctx, "catch_up")  # only the new holder has no current row
    await delivery.send_pending(db, state)
    await cm.emit(
        state,
        db,
        "directive.updated",
        {"directive_id": did, "team_id": goal["team_id"]},
        goal["team_id"],
    )
    await _hand_waiting(db, state, ctx, did)
    return {"agent": agent, "directive": did}


async def assign_directive(
    db: Database, state: Any, ctx: AuthContext, did: str, assign: Any
) -> dict[str, Any]:
    _need_write(ctx)
    r = await db.fetchone("SELECT * FROM goals WHERE id=?", (did,))
    if r is None:
        raise HubError(404, "directive not found")
    await _check_goal(db, ctx, r)
    routed: list[tuple[str, str | None, str]] = []
    team_id, targets = await _resolve_assign(db, ctx, assign, routed)
    await _check_targets(db, ctx, team_id, targets)
    for picked in routed:  # only now is it really theirs
        await roles.took(db, ctx, picked)
    async with db.write() as c:
        await roles.drop_directive_waits(c, did, "reassigned")
        for role in dict.fromkeys(x for x, holder, _ in routed if holder is None):
            await roles.queue_directive(c, ctx, role, did)
        await c.execute("DELETE FROM goal_assignees WHERE goal_id=?", (did,))
        for a, t in targets:
            await c.execute(
                "INSERT INTO goal_assignees(goal_id, agent_id, team_id) VALUES (?,?,?)", (did, a, t)
            )
        await c.execute(
            "UPDATE goals SET team_id=?, updated_at=?, version=version+1, authors=COALESCE(authors, '{}') WHERE id=?",
            (team_id, now(), did),
        )
        await audit(
            c,
            ctx.agent_id,
            "directive.assign",
            did,
            {"team": team_id, "agents": [a for a, _ in targets if a]},
        )
        await delivery.queue(db, c, did, ctx, "content")
    await delivery.send_pending(db, state)
    await cm.emit(
        state, db, "directive.updated", {"directive_id": did, "team_id": team_id}, team_id
    )
    await _hand_waiting(db, state, ctx, did)
    return await get_directive(db, ctx, did)


async def archive_directive(db: Database, state: Any, ctx: AuthContext, did: str) -> None:
    if not (cm.sees_all(ctx) or cm.is_director(ctx)):
        raise HubError(
            403, "only the owner, an admin, hub:teams or a directive writer can archive a directive"
        )
    r = await db.fetchone("SELECT team_id FROM goals WHERE id=?", (did,))
    if r is None:
        raise HubError(404, "directive not found")
    await _check_goal(db, ctx, r)
    async with db.write() as c:
        await c.execute(
            "UPDATE goals SET archived_at=COALESCE(archived_at, ?), updated_at=?, version=version+(archived_at IS NULL) WHERE id=?",
            (now(), now(), did),
        )
        await roles.drop_directive_waits(c, did, "the directive is archived")
        await audit(c, ctx.agent_id, "directive.archive", did)
        await delivery.queue(db, c, did, ctx, "stop")
    await delivery.send_pending(db, state)
    await cm.emit(
        state, db, "directive.updated", {"directive_id": did, "team_id": r["team_id"]}, r["team_id"]
    )
