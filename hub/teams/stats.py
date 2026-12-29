# pyright: reportOptionalSubscript=false

"""Team stats for the cards and the team page (docs/80-agent-teams-api.md §6)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.conn import Database
from hub.teams import common as cm
from hub.teams import service, waitmetrics

MIN_FINISH_S = 60.0  # claimed -> completed spans shorter than this do not count towards the average


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def team_stats(
    db: Database, ctx: AuthContext, team_ref: str, *, now: datetime | None = None
) -> dict[str, Any]:
    team = await cm.visible_team(db, ctx, team_ref)
    tid = team["id"]
    t0 = now or datetime.now(UTC)
    d28 = _iso(t0 - timedelta(days=28))
    ts = _iso(t0)
    # on time: completions in the last 28 d that were linked to a directive (due = directive due_at), else any task with a due_at
    rows = await db.fetchall(
        "SELECT t.updated_at AS done_at, COALESCE(t.due_at, g.due_at) AS due FROM tasks t LEFT JOIN goals g ON g.id=t.goal_id"
        " WHERE t.team_id=? AND t.state='completed' AND t.updated_at>=?",
        (tid, d28),
    )
    linked = [(r["done_at"], str(cm.due_kept(r["due"]))) for r in rows if r["due"]]
    m = len(linked)
    # any time of the day it was due is in time: the day where Ayman is, as he reads it
    n = sum(1 for done_at, due in linked if timefmt.ymd(done_at) <= timefmt.ymd(due))
    open_dues = await db.fetchall(
        "SELECT COALESCE(t.due_at, g.due_at) AS due FROM tasks t LEFT JOIN goals g ON g.id=t.goal_id WHERE t.team_id=?"
        " AND t.state IN ('submitted','working','input_required','review') AND COALESCE(t.due_at, g.due_at) IS NOT NULL",
        (tid,),
    )
    open_dues += await db.fetchall(
        "SELECT due_at AS due FROM goals WHERE (team_id=? OR id IN (SELECT goal_id FROM goal_assignees WHERE team_id=?))"
        " AND status IN ('active','paused') AND archived_at IS NULL AND due_at IS NOT NULL",
        (tid, tid),
    )
    late = sum(1 for r in open_dues if str(cm.due_kept(r["due"])) < ts)
    # 8 weekly buckets, Monday-based UTC, ending with the current week
    monday = (t0.astimezone(UTC) - timedelta(days=t0.astimezone(UTC).weekday())).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    start = monday - timedelta(weeks=7)
    done = await db.fetchall(
        "SELECT updated_at FROM tasks WHERE team_id=? AND state='completed' AND updated_at>=?",
        (tid, _iso(start)),
    )
    series = [0] * 8
    for r in done:
        d = datetime.fromisoformat(r["updated_at"].replace("Z", "+00:00"))
        idx = int((d - start).total_seconds() // (7 * 86400))
        if 0 <= idx < 8:
            series[idx] += 1
    durs = await db.fetchall(
        "SELECT claimed_at, updated_at FROM tasks WHERE team_id=? AND state='completed' AND claimed_at IS NOT NULL AND updated_at>=?",
        (tid, d28),
    )
    secs = [
        (
            datetime.fromisoformat(r["updated_at"].replace("Z", "+00:00"))
            - datetime.fromisoformat(r["claimed_at"].replace("Z", "+00:00"))
        ).total_seconds()
        for r in durs
    ]
    secs = [
        x for x in secs if x >= MIN_FINISH_S
    ]  # TASK-193: a backfill / instant move (backlog -> complete in seconds) is not work time
    avg = round(sum(secs) / len(secs) / 86400, 2) if secs else None
    avg_s = (
        round(sum(secs) / len(secs)) if secs else None
    )  # exact seconds: a 5-minute average must not round to 0.0 days
    members = await service._members(db, tid)
    busy = sum(1 for x in members if x["status"] in ("busy", "compacting"))
    pol = cm.loads(team["policies"], {})
    open_tasks = (
        await db.fetchone(
            "SELECT COUNT(*) n FROM tasks WHERE team_id=? AND state IN ('submitted','working','input_required','review')",
            (tid,),
        )
    )["n"]
    return {
        "team_id": tid, "on_time": {"n": n, "m": m}, "late": late, "health": "late" if late else "on_track",
        "finished_4w": len(rows), "finished_series": series, "avg_days_to_finish": avg, "avg_seconds_to_finish": avg_s,
        "capacity": {"busy": busy, "total": len(members), "open_tasks": open_tasks, "limit": pol.get("max_busy") or len(members)},
        "today": await waitmetrics.team_day(db, tid, t0, now=t0, waits=waitmetrics.waits_path()),
    }  # fmt: skip


async def all_team_cards(db: Database, ctx: AuthContext) -> list[dict[str, Any]]:
    out = []
    for t in await service.list_teams(db, ctx):
        s = await team_stats(db, ctx, t["id"])
        n = (await db.fetchone(
            "SELECT COUNT(*) n FROM goals WHERE (team_id=? OR id IN (SELECT goal_id FROM goal_assignees WHERE team_id=?))"
            " AND status IN ('active','paused') AND archived_at IS NULL", (t["id"], t["id"])))["n"]  # fmt: skip
        out.append({"team": t, "stats": s, "directives_open": n})
    return out
