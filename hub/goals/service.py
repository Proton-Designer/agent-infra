"""Goals (docs/70-control-center.md section 5): what the tasks are for.

Rules (enforced here, not in the routes, so REST and MCP cannot differ):
  * create / update / link need the scope `hub:goals`, which only owner and local tiers can hold;
  * owner/local callers with `hub:read` read every goal and its tasks (ids, state, assignee: never task text);
  * a public or external agent can read ONLY the id and title of a goal that one of ITS OWN tasks is linked to;
  * `brain_refs` are Drive file ids (pointers only); nothing here stores or returns a note body;
  * every mutation is audited."""

from __future__ import annotations

import json
import re
from datetime import date
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.rooms.errors import HubError

STATUSES = ("active", "paused", "done", "dropped")
PRIVILEGED = ("owner", "local")
DRIVE_ID = re.compile(r"^[A-Za-z0-9_-]{10,100}$")
MAX_TITLE, MAX_WHY, MAX_REFS = 200, 4000, 20
LIST_WHY_CHARS = 280
_UNSET: Any = object()


def _need(ctx: AuthContext, scope: str) -> None:
    if scope not in ctx.scopes or ctx.tier not in PRIVILEGED:
        raise HubError(403, f"missing scope {scope}")


def _privileged_reader(ctx: AuthContext) -> bool:
    return ctx.tier in PRIVILEGED and "hub:read" in ctx.scopes


def _check_fields(
    title: str | None, why: str | None, status: str | None, target: str | None, refs: Any
) -> None:
    if title is not None and not (1 <= len(title.strip()) <= MAX_TITLE):
        raise HubError(422, f"title must be 1..{MAX_TITLE} characters")
    if why is not None and len(why) > MAX_WHY:
        raise HubError(422, f"why is at most {MAX_WHY} characters")
    if status is not None and status not in STATUSES:
        raise HubError(422, f"status must be one of {', '.join(STATUSES)}")
    if target is not None:
        try:
            date.fromisoformat(target)
        except ValueError:
            raise HubError(422, "target_date must be YYYY-MM-DD") from None
    if refs is not None:
        if not isinstance(refs, list) or len(refs) > MAX_REFS:
            raise HubError(422, f"brain_refs is a list of at most {MAX_REFS} Drive ids")
        if any(not isinstance(r, str) or not DRIVE_ID.match(r) for r in refs):
            raise HubError(422, "brain_refs must be Drive file ids (pointers, never note text)")


async def _agent_exists(db: Database, agent_id: str) -> None:
    if not await db.fetchone("SELECT 1 FROM agents WHERE id=?", (agent_id,)):
        raise HubError(404, "owner agent not found")


def _row(r: Any) -> dict[str, Any]:
    return {
        "id": r["id"], "title": r["title"], "why": r["why"], "owner_id": r["owner_id"],
        "status": r["status"], "target_date": r["target_date"],
        "brain_refs": json.loads(r["brain_refs"] or "[]"),
        "created_at": r["created_at"], "updated_at": r["updated_at"],
    }  # fmt: skip


async def _progress(db: Database, goal_id: str) -> dict[str, int]:
    rows = await db.fetchall(
        "SELECT state, COUNT(*) AS n FROM tasks WHERE goal_id=? GROUP BY state", (goal_id,)
    )
    by = {r["state"]: r["n"] for r in rows}
    total = sum(
        n for s, n in by.items() if s != "canceled"
    )  # a canceled task is not part of the goal
    return {"done": by.get("completed", 0), "total": total, **{f"n_{s}": n for s, n in by.items()}}


async def create_goal(
    db: Database,
    ctx: AuthContext,
    title: str,
    *,
    why: str | None = None,
    owner_id: str | None = None,
    target_date: str | None = None,
    brain_refs: list[str] | None = None,
) -> dict[str, Any]:
    _need(ctx, "hub:goals")
    _check_fields(title, why, None, target_date, brain_refs)
    owner = owner_id or ctx.agent_id
    await _agent_exists(db, owner)
    gid, t = new_id(), now()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO goals(id, title, why, owner_id, status, target_date, brain_refs, created_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (gid, title.strip(), why, owner, "active", target_date, json.dumps(brain_refs or []), t, t),
        )  # fmt: skip
        await audit(c, ctx.agent_id, "goal.create", gid, {"owner": owner})
    return await get_goal(db, ctx, gid)


async def update_goal(
    db: Database,
    ctx: AuthContext,
    goal_id: str,
    *,
    title: Any = _UNSET,
    why: Any = _UNSET,
    status: Any = _UNSET,
    owner_id: Any = _UNSET,
    target_date: Any = _UNSET,
    brain_refs: Any = _UNSET,
) -> dict[str, Any]:
    _need(ctx, "hub:goals")
    sets = {
        k: v
        for k, v in dict(title=title, why=why, status=status, owner_id=owner_id,
                         target_date=target_date, brain_refs=brain_refs).items()
        if v is not _UNSET
    }  # fmt: skip
    if not sets:
        raise HubError(422, "nothing to change")
    _check_fields(
        sets.get("title"), sets.get("why"), sets.get("status"), sets.get("target_date"),
        sets.get("brain_refs"),
    )  # fmt: skip
    if sets.get("title") is None and "title" in sets:
        raise HubError(422, "title cannot be empty")
    if sets.get("status") is None and "status" in sets:
        raise HubError(422, "status cannot be empty")
    if sets.get("owner_id"):
        await _agent_exists(db, sets["owner_id"])
    if "brain_refs" in sets:
        sets["brain_refs"] = json.dumps(sets["brain_refs"] or [])
    if "title" in sets:
        sets["title"] = sets["title"].strip()
    async with db.write() as c:
        async with c.execute(
            "SELECT team_id, definition_of_done, authors FROM goals WHERE id=?", (goal_id,)
        ) as cur:
            row = await cur.fetchone()
            if row is None:
                raise HubError(404, "goal not found")
        if row["team_id"] and "title" in sets:
            from hub.teams import common as cm

            cm.check_title(
                sets["title"]
            )  # TASK-195b: a team directive is a goals row too: the same 60-character rule as /v1/directives
        # TASK-210A review M1: a directive's title, state, owner and date are changed ONLY by the directives service (it records who wrote
        # what, bumps the version and tells the holders); this older API keeps `why` and the Brain links
        is_directive = (
            row["team_id"] or row["definition_of_done"] is not None or row["authors"] is not None
        )
        if is_directive and set(sets) & {"title", "status", "owner_id", "target_date"}:
            raise HubError(
                409, "this is a directive: change it with /v1/directives (update_directive)"
            )
        cols = ", ".join(f"{k}=?" for k in sets)  # column names come from the fixed set above
        await c.execute(
            f"UPDATE goals SET {cols}, updated_at=? WHERE id=?", (*sets.values(), now(), goal_id)
        )
        await audit(c, ctx.agent_id, "goal.update", goal_id, {"fields": sorted(sets)})
    return await get_goal(db, ctx, goal_id)


async def list_goals(
    db: Database, ctx: AuthContext, status: str | None = None, limit: int = 100
) -> list[dict[str, Any]]:
    if not _privileged_reader(ctx):
        raise HubError(403, "this tier cannot list goals")
    if status is not None and status not in STATUSES:
        raise HubError(422, f"status must be one of {', '.join(STATUSES)}")
    q, args = "SELECT * FROM goals", []
    if status:
        q, args = q + " WHERE status=?", [status]
    rows = await db.fetchall(
        q + " ORDER BY created_at DESC LIMIT ?", (*args, max(1, min(limit, 200)))
    )
    out = []
    for r in rows:
        g = _row(r)
        if (
            g["why"] and len(g["why"]) > LIST_WHY_CHARS
        ):  # the list view carries a short why; get_goal has it all
            g["why"] = g["why"][:LIST_WHY_CHARS] + "..."
            g["why_truncated"] = True
        out.append({**g, "progress": await _progress(db, r["id"])})
    return out


async def get_goal(db: Database, ctx: AuthContext, goal_id: str) -> dict[str, Any]:
    r = await db.fetchone("SELECT * FROM goals WHERE id=?", (goal_id,))
    if _privileged_reader(ctx):
        if r is None:
            raise HubError(404, "goal not found")
        tasks = await db.fetchall(
            "SELECT message_id, state, assignee_id, updated_at FROM tasks WHERE goal_id=?"
            " ORDER BY updated_at DESC LIMIT 200",
            (goal_id,),
        )
        return {
            **_row(r),
            "progress": await _progress(db, goal_id),
            "tasks": [dict(t) for t in tasks],
        }
    # public / external: the title of a goal one of THEIR OWN tasks serves, nothing else
    held = await db.fetchone(
        "SELECT 1 FROM tasks WHERE goal_id=? AND assignee_id=? LIMIT 1", (goal_id, ctx.agent_id)
    )
    if r is None or held is None:
        raise HubError(404, "goal not found")  # same answer as a missing goal: no probing
    return {"id": r["id"], "title": r["title"]}


async def link_task(
    db: Database, ctx: AuthContext, message_id: str, goal_id: str | None
) -> dict[str, Any]:
    """Link a task to a goal, or unfile it (goal_id None)."""
    _need(ctx, "hub:goals")
    async with db.write() as c:
        async with c.execute("SELECT 1 FROM tasks WHERE message_id=?", (message_id,)) as cur:
            if await cur.fetchone() is None:
                raise HubError(404, "task not found")
        if goal_id is not None:
            async with c.execute("SELECT status FROM goals WHERE id=?", (goal_id,)) as cur:
                g = await cur.fetchone()
            if g is None:
                raise HubError(404, "goal not found")
        await c.execute("UPDATE tasks SET goal_id=? WHERE message_id=?", (goal_id, message_id))
        await audit(c, ctx.agent_id, "goal.link_task", message_id, {"goal": goal_id})
    return {"message_id": message_id, "goal_id": goal_id}


async def unlink_task(
    db: Database, ctx: AuthContext, message_id: str, goal_id: str
) -> dict[str, Any]:
    """Unfile a task, but only from the goal it is actually linked to."""
    cur = await db.fetchone("SELECT goal_id FROM tasks WHERE message_id=?", (message_id,))
    if cur is None:
        _need(ctx, "hub:goals")
        raise HubError(404, "task not found")
    if cur["goal_id"] != goal_id:
        _need(ctx, "hub:goals")
        raise HubError(404, "task is not linked to that goal")
    return await link_task(db, ctx, message_id, None)


async def task_goal(db: Database, message_id: str) -> dict[str, Any] | None:
    """{id, title} of the goal a task serves (what a task holder may see), or None."""
    r = await db.fetchone(
        "SELECT g.id, g.title FROM tasks t JOIN goals g ON g.id=t.goal_id WHERE t.message_id=?",
        (message_id,),
    )
    return dict(r) if r else None


# --------------------------------------------------------------------------- ui_acks (owner only)
async def ack(db: Database, ctx: AuthContext, kind: str, ref: str) -> None:
    if ctx.tier != "owner":
        raise HubError(403, "only the owner can acknowledge console items")
    if not (1 <= len(kind) <= 40 and 1 <= len(ref) <= 200):
        raise HubError(422, "bad kind/ref")
    async with db.write() as c:
        await c.execute(
            "INSERT INTO ui_acks(owner_id, kind, ref, acked_at) VALUES (?,?,?,?)"
            " ON CONFLICT(owner_id, kind, ref) DO UPDATE SET acked_at=excluded.acked_at",
            (ctx.agent_id, kind, ref, now()),
        )


async def acked(db: Database, owner_id: str, kind: str) -> set[str]:
    rows = await db.fetchall(
        "SELECT ref FROM ui_acks WHERE owner_id=? AND kind=?", (owner_id, kind)
    )
    return {r["ref"] for r in rows}
