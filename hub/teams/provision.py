# pyright: reportOptionalSubscript=false

"""Provision runs (docs/80-agent-teams-api.md §7): the hub stores and streams them; eng3's engine writes the steps.
One row per event in `provision_runs`; the run header is the row with step='_run'."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now
from hub.rooms.errors import HubError
from hub.rules import guard as rule_locks
from hub.rules import service as rules
from hub.teams import common as cm

ACTIONS = (
    "create", "start", "stop", "pause", "resume", "edit", "archive", "delete", "member_stop", "member_resume",
    "member_sleep", "member_restart",
)  # fmt: skip
STEP_STATES = ("pending", "running", "ok", "failed", "skipped")
STEP = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
SILENT_AFTER = timedelta(minutes=30)
DEFAULT_STATUS = {
    "create": "running", "start": "running", "resume": "running", "stop": "stopped", "pause": "paused",
}  # fmt: skip


def _can_drive(ctx: AuthContext) -> bool:
    """Engine / host / supervisor identities: owner, admin or a director."""
    return cm.sees_all(ctx)


async def _only_own_host(db: Database, ctx: AuthContext, host: str | None) -> str | None:
    """A host's supervisor identity (hub:provision, not admin) lists, claims and reads runs of ITS OWN machine only: the MacBook's
    token cannot touch a Mini team. Owner and admin see every host. Returns the host the caller is limited to (None = unlimited)."""
    from hub.teams import identities

    if cm.is_owner(ctx) or cm.is_admin(ctx) or not identities.is_provisioner(ctx):
        return None
    row = await db.fetchone(
        "SELECT machine FROM agents WHERE id=? AND revoked_at IS NULL", (ctx.agent_id,)
    )
    mine = row["machine"] if row else None
    if not mine or (host is not None and host != mine):
        raise HubError(403, "this supervisor serves another machine")
    return str(mine)


async def _run_host(db: Database, run: dict[str, Any]) -> str | None:
    row = await db.fetchone("SELECT host FROM teams WHERE id=?", (run["team_id"],))
    return str(row["host"]) if row else None


BUTTON_ACTIONS = (
    "create", "start", "stop", "pause", "resume", "archive", "delete", "member_stop", "member_resume", "member_sleep",
    "member_restart",
)  # fmt: skip
# A start/stop/pause/resume no host took in this long is CANCELLED, for real: no host can list or claim it afterwards, so it
# cannot run later behind the owner's back. Archive and delete never expire: they stay on the page until a host takes them.
UNCLAIMED_STALE = timedelta(minutes=10)
EXPIRES = (
    "start",
    "stop",
    "pause",
    "resume",
    "member_stop",
    "member_resume",
    "member_sleep",
    "member_restart",
)
ENDED = ("succeeded", "failed", "cancelled")
EXPIRED_WHY = "no host took it within 10 minutes"
_OPEN_SQL = (
    "SELECT p.run_id, p.action, p.at,"
    " EXISTS (SELECT 1 FROM provision_runs r WHERE r.run_id=p.run_id AND r.step='_run' AND r.state='running') AS claimed"
    " FROM provision_runs p WHERE p.team_id=? AND p.step='_run' AND p.state='requested'"
    " AND p.action IN ('create','start','stop','pause','resume','archive','delete','member_stop','member_resume',"
    " 'member_sleep','member_restart')"
    " AND NOT EXISTS (SELECT 1 FROM provision_runs q WHERE q.run_id=p.run_id AND q.step='_run'"
    " AND q.state IN ('succeeded','failed','cancelled'))"
    # a create no host has taken yet does not block: Stop is how a team that never gets set up is called off
    " AND (p.action<>'create' OR EXISTS (SELECT 1 FROM provision_runs w WHERE w.run_id=p.run_id AND w.step='_run'"
    " AND w.state='running')) ORDER BY p.at DESC, p.rowid DESC"
)


def _stale_before(now_dt: datetime | None = None) -> str:
    cut = (now_dt or datetime.now(UTC)) - UNCLAIMED_STALE
    return cut.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _unclaimed_sql(actions: tuple[str, ...], team: bool, before: bool) -> str:
    return (
        "SELECT p.run_id, p.team_id, p.action FROM provision_runs p WHERE p.step='_run' AND p.state='requested'"  # noqa: S608
        f" AND p.action IN ({','.join('?' * len(actions))})"
        " AND NOT EXISTS (SELECT 1 FROM provision_runs q WHERE q.run_id=p.run_id AND q.step='_run' AND q.state<>'requested')"
        + (" AND p.team_id=?" if team else "")
        + (" AND p.at<?" if before else "")
    )


async def cancel_unclaimed(
    c: Any,
    actions: tuple[str, ...],
    why: str,
    *,
    team_id: str | None = None,
    before: str | None = None,
) -> None:
    """On an open write transaction: end the runs no host has claimed, so that none ever can."""
    args = (*actions, *([team_id] if team_id else []), *([before] if before else []))
    async with c.execute(_unclaimed_sql(actions, bool(team_id), bool(before)), args) as cur:
        rows = await cur.fetchall()
    for r in rows:
        await c.execute(
            "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)",
            (new_id(), r["team_id"], r["run_id"], r["action"], "_run", "cancelled", why, now()),
        )  # fmt: skip
        await audit(
            c, "system", "provision.cancel", r["run_id"], {"team": r["team_id"], "why": why}
        )


async def expire_stale(db: Database) -> None:
    """Cancel what waited too long. Asked before runs are listed, claimed or shown; writes only when there is something."""
    cutoff = _stale_before()
    if await db.fetchone(_unclaimed_sql(EXPIRES, False, True), (*EXPIRES, cutoff)) is None:
        return
    async with db.write() as c:
        await cancel_unclaimed(c, EXPIRES, EXPIRED_WHY, before=cutoff)


async def open_run(c: Any, team_id: str) -> dict[str, Any] | None:
    """The team's run (any of BUTTON_ACTIONS) that is still waiting or running, if any. On a write transaction, so two
    clicks cannot both find none."""
    await cancel_unclaimed(c, EXPIRES, EXPIRED_WHY, team_id=team_id, before=_stale_before())
    async with c.execute(_OPEN_SQL, (team_id,)) as cur:
        r = await cur.fetchone()
    return {"id": r["run_id"], "team_id": team_id, "action": r["action"]} if r else None


def _steps(rows: list[Any]) -> list[dict[str, Any]]:
    """One line per step, in the order they started, with the latest state and detail."""
    got: dict[str, dict[str, Any]] = {}
    for r in rows:
        if r["step"] != "_run":
            got[r["step"]] = {"step": r["step"], "state": r["state"], "detail": r["detail"] or ""}
    return list(got.values())


async def button_state(db: Database, team_id: str) -> dict[str, Any]:
    """For the team page's controls, from the newest such run: `pending` (still going), `failed` or `cancelled` (why), and for
    an archive or delete its `steps` and the host's reason when it kept the folder (`kept`)."""
    out: dict[str, Any] = {
        "pending": None,
        "failed": None,
        "cancelled": None,
        "steps": [],
        "kept": "",
    }
    await expire_stale(db)
    for r in await db.fetchall(_OPEN_SQL, (team_id,)):
        since = datetime.fromisoformat(r["at"].replace("Z", "+00:00"))
        waited = (datetime.now(UTC) - since).total_seconds()
        out["pending"] = {
            "id": r["run_id"],
            "action": r["action"],
            "unclaimed_s": 0 if r["claimed"] else int(waited),
        }
        if r["action"] in ("archive", "delete"):
            out["steps"] = _steps(await _rows(db, r["run_id"]))
        return out
    marks = ",".join("?" * len(BUTTON_ACTIONS))  # placeholders only
    last = await db.fetchone(
        "SELECT run_id, action FROM provision_runs WHERE team_id=? AND step='_run' AND state='requested'"  # noqa: S608
        f" AND action IN ({marks}) ORDER BY at DESC, rowid DESC LIMIT 1",
        (team_id, *BUTTON_ACTIONS),
    )
    if last is None:
        return out
    rows = await _rows(db, last["run_id"])
    steps = _steps(rows)
    if last["action"] in ("archive", "delete"):
        out["steps"] = steps
        out["kept"] = next(
            (
                x["detail"].removeprefix("skipped:").strip()
                for x in steps
                if x["detail"].startswith("skipped:")
            ),
            "",
        )
    gone = next((r for r in rows if r["step"] == "_run" and r["state"] == "cancelled"), None)
    if gone is not None:
        out["cancelled"] = {"action": last["action"], "why": gone["detail"] or ""}
    end = next((r for r in rows if r["step"] == "_run" and r["state"] == "failed"), None)
    if end is not None:
        bad = next((x for x in reversed(steps) if x["state"] == "failed"), None)
        why = end["detail"] or (f"{bad['step']}: {bad['detail'] or 'failed'}" if bad else "")
        out["failed"] = {"action": last["action"], "error": why or "the host gave no reason"}
    return out


async def create_run(
    c: Any, team_id: str, action: str, by: str | None, options: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Insert the header row on an open write transaction. Returns {id, ...}."""
    rid, ts = new_id(), now()
    await c.execute(
        "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)",
        (new_id(), team_id, rid, action, "_run", "requested", json.dumps({"requested_by": by, "options": options or {}}), ts),
    )  # fmt: skip
    return {"id": rid, "team_id": team_id, "action": action}


async def archive_now(c: Any, team_id: str, ts: str) -> None:
    """Archive on an open write transaction: status, members soft-removed (states dropped), room archived."""
    await c.execute("UPDATE teams SET status='archived', updated_at=? WHERE id=?", (ts, team_id))
    await c.execute(
        "UPDATE team_members SET removed_at=? WHERE team_id=? AND removed_at IS NULL", (ts, team_id)
    )
    await c.execute("DELETE FROM team_member_state WHERE team_id=?", (team_id,))
    await c.execute(
        "UPDATE rooms SET archived_at=? WHERE id=(SELECT room_id FROM teams WHERE id=?) AND archived_at IS NULL",
        (ts, team_id),
    )


async def announce_run(state: Any, db: Database, run: dict[str, Any], host: str) -> None:
    """After commit: tell directors (poll-free engines) and run the in-process provisioner if one is registered."""
    await cm.emit(
        state,
        db,
        "provision.requested",
        {"run_id": run["id"], "team_id": run["team_id"], "action": run["action"], "host": host},
        run["team_id"],
    )
    fn = getattr(state, "provisioner", None)
    if fn is None:
        return

    async def go() -> None:
        try:
            await fn(await get_run_internal(db, run["id"]), state)
        except Exception:
            cm.log.exception("provisioner crashed", extra={"run": run["id"]})

    task = asyncio.create_task(go())
    tasks = getattr(state, "_provision_tasks", None)
    if tasks is None:
        tasks = state._provision_tasks = set()
    tasks.add(task)
    task.add_done_callback(tasks.discard)


def _detail(s: str | None) -> Any:
    return cm.loads(s, s)


async def _rows(db: Database, run_id: str) -> list[Any]:
    return await db.fetchall(
        "SELECT * FROM provision_runs WHERE run_id=? ORDER BY at, rowid", (run_id,)
    )


def _fold(rows: list[Any]) -> dict[str, Any] | None:
    if not rows:
        return None
    head = [r for r in rows if r["step"] == "_run"]
    first = head[0]
    last = head[-1]
    info = cm.loads(first["detail"], {})
    steps = [
        {"step": r["step"], "state": r["state"], "detail": r["detail"], "at": r["at"]}
        for r in rows
        if r["step"] != "_run"
    ]
    started = next((h["at"] for h in head if h["state"] == "running"), None)
    fin = last["at"] if last["state"] in ENDED else None
    claimed = next(
        (cm.loads(h["detail"], {}).get("claimed_by") for h in head if h["state"] == "running"), None
    )
    return {
        "id": first["run_id"], "team_id": first["team_id"], "action": first["action"], "state": last["state"],
        "requested_by": info.get("requested_by") if isinstance(info, dict) else None,
        "options": (info.get("options") if isinstance(info, dict) else None) or {},
        "created_at": first["at"], "started_at": started, "finished_at": fin, "claimed_by": claimed,
        "steps": steps,
    }  # fmt: skip


async def get_run_internal(db: Database, run_id: str) -> dict[str, Any]:
    run = _fold(await _rows(db, run_id))
    if run is None:
        raise HubError(404, "run not found")
    return run


async def get_run(db: Database, ctx: AuthContext, run_id: str) -> dict[str, Any]:
    run = await get_run_internal(db, run_id)
    team = await cm.team_row(db, run["team_id"])
    if team is None or not (_can_drive(ctx) or await cm.member_of(db, team["id"], ctx.agent_id)):
        raise HubError(404, "run not found")
    return run


async def list_runs(
    db: Database, ctx: AuthContext, team_id: str, limit: int = 20
) -> list[dict[str, Any]]:
    await cm.visible_team(db, ctx, team_id)
    ids = await db.fetchall(
        "SELECT run_id FROM provision_runs WHERE team_id=? AND step='_run' AND state='requested' ORDER BY at DESC, rowid DESC LIMIT ?",
        (team_id, max(1, min(limit, 20))),
    )
    return [await get_run_internal(db, r["run_id"]) for r in ids]


async def pending(
    db: Database,
    ctx: AuthContext,
    *,
    state: str | None = "requested",
    host: str | None = None,
    team: str | None = None,
) -> list[dict[str, Any]]:
    if not _can_drive(ctx):
        raise HubError(403, "only a director/host identity can list runs")
    host = (
        await _only_own_host(db, ctx, None) or host
    )  # a supervisor sees its own machine's runs, whatever it asked for
    await expire_stale(db)
    q = "SELECT p.run_id FROM provision_runs p JOIN teams t ON t.id=p.team_id WHERE p.step='_run' AND p.state='requested'"
    args: list[Any] = []
    if host:
        q += " AND t.host=?"
        args.append(host)
    if team:
        q += " AND p.team_id=?"
        args.append(team)
    if state == "requested":
        # in SQL, or finished runs fill the 100 oldest rows and a new one is never listed (this is also polled every second)
        q += " AND NOT EXISTS (SELECT 1 FROM provision_runs x WHERE x.run_id=p.run_id AND x.step='_run' AND x.state<>'requested')"
    rows = await db.fetchall(q + " ORDER BY p.at LIMIT 100", tuple(args))
    runs = [await get_run_internal(db, r["run_id"]) for r in rows]
    return [r for r in runs if state is None or r["state"] == state]


async def claim_run(
    db: Database, state: Any, ctx: AuthContext, run_id: str, claimed_by: str | None = None
) -> dict[str, Any]:
    if not _can_drive(ctx):
        raise HubError(403, "only a director/host identity can claim a run")
    await expire_stale(db)
    run = await get_run_internal(db, run_id)
    await _only_own_host(db, ctx, await _run_host(db, run))
    async with db.write() as c:
        async with c.execute(
            "SELECT state FROM provision_runs WHERE run_id=? AND step='_run' ORDER BY at DESC, rowid DESC LIMIT 1",
            (run_id,),
        ) as cur:
            cur_state = (await cur.fetchone())["state"]
        if cur_state != "requested":
            raise HubError(409, f"run is {cur_state}")
        await c.execute(
            "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)",
            (new_id(), run["team_id"], run_id, run["action"], "_run", "running", json.dumps({"claimed_by": claimed_by or ctx.agent_id, "agent": ctx.agent_id}), now()),
        )  # fmt: skip
        await audit(c, ctx.agent_id, "provision.claim", run_id, {"team": run["team_id"]})
    await cm.emit(
        state,
        db,
        "provision.step",
        {
            "run_id": run_id,
            "team_id": run["team_id"],
            "step": "_run",
            "state": "running",
            "detail": None,
            "at": now(),
        },
        run["team_id"],
    )
    return await get_run_internal(db, run_id)


async def _claimer_check(db: Database, ctx: AuthContext, run: dict[str, Any], run_id: str) -> None:
    if cm.is_owner(ctx) or cm.is_admin(ctx):
        return
    head = await db.fetchall(
        "SELECT detail FROM provision_runs WHERE run_id=? AND step='_run' AND state='running'",
        (run_id,),
    )
    if not head or cm.loads(head[0]["detail"], {}).get("agent") != ctx.agent_id:
        raise HubError(403, "only the run's claimer (or owner/admin) can write steps")


async def step(
    db: Database,
    state: Any,
    ctx: AuthContext,
    run_id: str,
    step_name: str,
    step_state: str,
    detail: str | None = None,
) -> dict[str, Any]:
    if not STEP.match(step_name) or step_name == "_run":
        raise HubError(422, "bad step name")
    if step_state not in STEP_STATES:
        raise HubError(422, f"state must be one of {', '.join(STEP_STATES)}")
    if detail is not None and len(detail) > 500:
        raise HubError(422, "detail is at most 500 characters")
    run = await get_run_internal(db, run_id)
    if run["state"] != "running":
        raise HubError(409, f"run is {run['state']}")
    await _claimer_check(db, ctx, run, run_id)
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)",
            (new_id(), run["team_id"], run_id, run["action"], step_name, step_state, detail, ts),
        )  # fmt: skip
        await audit(
            c, ctx.agent_id, "provision.step", run_id, {"step": step_name, "state": step_state}
        )
    await cm.emit(
        state,
        db,
        "provision.step",
        {
            "run_id": run_id,
            "team_id": run["team_id"],
            "step": step_name,
            "state": step_state,
            "detail": detail,
            "at": ts,
        },
        run["team_id"],
    )
    return {"ok": True}


async def finish_run(
    db: Database,
    state: Any,
    ctx: AuthContext,
    run_id: str,
    result: str,
    team_status: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    if result not in ("succeeded", "failed"):
        raise HubError(422, "state must be succeeded or failed")
    if team_status is not None and team_status not in cm.TEAM_STATUSES:
        raise HubError(422, "bad team_status")
    run = await get_run_internal(db, run_id)
    if run["state"] != "running":
        raise HubError(409, f"run is {run['state']}")
    await _claimer_check(db, ctx, run, run_id)
    # an edit that failed (one added member did not start, say) is reported on the run: the team itself runs as it did
    if team_status is None and not (
        result == "failed"
        and run["action"]
        in ("edit", "member_stop", "member_resume", "member_sleep", "member_restart")
    ):  # these leave the team as it was
        team_status = "failed" if result == "failed" else DEFAULT_STATUS.get(run["action"])
    ts = now()
    archives = run["action"] in ("archive", "delete") and result == "succeeded"
    # an archive Ayman asked for is his, whoever's host carries it out
    by = run["requested_by"] if archives else None
    async with rule_locks.guarded_write(db, ctx, run["team_id"], "finishing a run", by=by) as c:
        await c.execute(
            "INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)",
            (new_id(), run["team_id"], run_id, run["action"], "_run", result, detail, ts),
        )  # fmt: skip
        if team_status:
            await c.execute(
                "UPDATE teams SET status=?, updated_at=? WHERE id=?",
                (team_status, ts, run["team_id"]),
            )
        if archives:
            await archive_now(
                c, run["team_id"], ts
            )  # the host tore the team down: now the hub forgets its members
        await audit(
            c,
            ctx.agent_id,
            "provision.finish",
            run_id,
            {"state": result, "team_status": team_status},
        )
    await cm.emit(
        state,
        db,
        "provision.done",
        {"run_id": run_id, "team_id": run["team_id"], "state": result, "team_status": team_status},
        run["team_id"],
    )
    await cm.emit(state, db, "team.updated", {"team_id": run["team_id"]}, run["team_id"])
    return await get_run_internal(db, run_id)


async def sweep_silent(db: Database, state: Any, *, now_dt: datetime | None = None) -> list[str]:
    """Fail runs that have been `running` for > 30 min without any step ("engine went silent"). Called from the reaper."""
    cutoff = (
        ((now_dt or datetime.now(UTC)) - SILENT_AFTER)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )
    silent = (
        "SELECT run_id, team_id, action FROM provision_runs p WHERE step='_run' AND state='running'"
        " AND NOT EXISTS (SELECT 1 FROM provision_runs q WHERE q.run_id=p.run_id AND q.step='_run' AND q.state IN ('succeeded','failed'))"
        " AND (SELECT MAX(at) FROM provision_runs z WHERE z.run_id=p.run_id) < ?"
    )
    rows = await db.fetchall(silent, (cutoff,))
    out = []
    for r in rows:
        ts = now()
        async with db.write() as c:
            if not await db.fetchone(f"{silent} AND p.run_id=?", (cutoff, r["run_id"])):
                continue  # it reported a step, or ended, since it was read
            await c.execute("INSERT INTO provision_runs(id, team_id, run_id, action, step, state, detail, at) VALUES (?,?,?,?,?,?,?,?)", (new_id(), r["team_id"], r["run_id"], r["action"], "_run", "failed", "engine went silent", ts))  # fmt: skip
            await c.execute(
                "UPDATE teams SET status='failed', updated_at=? WHERE id=?", (ts, r["team_id"])
            )
        await cm.emit(
            state,
            db,
            "provision.done",
            {
                "run_id": r["run_id"],
                "team_id": r["team_id"],
                "state": "failed",
                "team_status": "failed",
            },
            r["team_id"],
        )
        out.append(r["run_id"])
    return out


async def stream(
    db: Database, ctx: AuthContext, team_id: str, run_id: str | None
) -> AsyncGenerator[tuple[str, dict[str, Any]], None]:
    """Frames for the SSE endpoint: the run's current state, its steps so far, then live events until `done`."""
    team = await cm.visible_team(db, ctx, team_id)
    if run_id is None:
        runs = await list_runs(db, ctx, team["id"], 1)
        if not runs:
            raise HubError(404, "no runs")
        run_id = str(runs[0]["id"])
    q = cm.BUS.open()
    try:
        run = await get_run_internal(db, run_id)
        if run["team_id"] != team["id"]:
            raise HubError(404, "run not found")
        yield "run", {"run": run}
        if run["state"] in ENDED:
            yield (
                "done",
                {
                    "run_id": run_id,
                    "state": run["state"],
                    "team_status": (await cm.team_row(db, team["id"]))["status"],
                },
            )
            return
        while True:
            try:
                type_, data = await asyncio.wait_for(q.get(), 15)
            except TimeoutError:
                yield "ping", {}
                continue
            if (
                type_ == cm.RESYNC
            ):  # events were dropped for us: end the stream, the client reconnects and gets the full state
                yield "resync", data
                return
            if data.get("run_id") != run_id:
                continue
            if type_ == "provision.step":
                yield "step", data
            elif type_ == "provision.done":
                yield "done", data
                return
    finally:
        cm.BUS.close(q)


async def _may_read_brain(db: Database, agent_id: str) -> bool:
    row = await db.fetchone(
        "SELECT scopes FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
    )
    return bool(row) and "brain:read" in (row["scopes"] or "")


async def team_spec(db: Database, ctx: AuthContext, run_id: str) -> dict[str, Any]:
    from hub.teams import service

    if not _can_drive(ctx):
        raise HubError(403, "only a director/host identity can read a run spec")
    run = await get_run_internal(db, run_id)
    await _only_own_host(db, ctx, await _run_host(db, run))
    team = await service.get_team(db, ctx, run["team_id"])
    ready = [m["agent_id"] for m in team["members"] if m["agent_ready"]]
    members = [
        m
        | {
            "no_subagents": await _launch_without_subagents(db, m["agent_id"]),
            "brain": await _may_read_brain(db, m["agent_id"]),
        }
        for m in team["members"]
    ]
    return {"run": run, "team": team, "members": members, "policies": team["policies"], "host": team["host"], "home_dir": team["home_dir"], "hierarchy": team["hierarchy"], "agents_ready": ready, "room_id": team["room_id"]}  # fmt: skip


async def _launch_without_subagents(db: Database, agent_id: str) -> bool | None:
    """RULES.md: what the member's launch settings deny. Only what stands without a mode: a mode ends while the member keeps
    running, and its own rules gate enforces it for exactly as long as it lasts. None (an agent the hub does not know yet) leaves
    the team policy in charge."""
    try:
        got = await rules.resolve_agent(db, agent_id)
    except HubError:
        return None
    modes = {m["ruleset"] for m in got["active_modes"]}
    for r in got["rules"]:
        if r["key"] == "no_subagents" and r["value"] is True:
            said = [r, *r.get("overridden", [])]
            return any(s["value"] is True and s["source"]["ruleset"] not in modes for s in said)
    return False
