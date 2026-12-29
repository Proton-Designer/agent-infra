# pyright: reportOptionalSubscript=false

"""HUB-WAIT-METRICS: per team and day, how long agents were WORKING and how long they were WAITING, and how many features went live.

Everything is derived from what the hub already records, nothing new is asked of an agent:
  working   the team members' turns (agent_turns: a turn is from a prompt to the end of its reply), clipped to the day.
  waiting   time a member was NOT in a turn while a card assigned to them was open (submitted / working / input_required): idle with
            assigned work. A card is open from the message that made it until its first move to review, completed, canceled or
            failed (audit_log task.stage, or task.update for update_task), else until now, without the time it was parked.
            Overlapping cards count once.
  queued    of that waiting, the time spent in the agent-job queue (`waits.jsonl` of agent-job, this host only): a pending test.
  live      cards of the team that reached completed that day (a completion is a feature live: derive completes a card only when
            its tip is in what is live).
Hours are rounded to 0.1. A day is a UTC calendar day."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub.db.conn import Database


def waits_path() -> Path:
    return (
        Path(os.environ.get("AGENT_JOBS_DIR") or "~/.local/state/agent-jobs").expanduser()
        / "waits.jsonl"
    )


OPEN = ("submitted", "working", "input_required")
CLOSING = ("review", "completed", "canceled", "failed")


def _t(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def merge(spans: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for a, b in sorted(s for s in spans if s[1] > s[0]):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def clip(spans: list[tuple[float, float]], lo: float, hi: float) -> list[tuple[float, float]]:
    return [(max(a, lo), min(b, hi)) for a, b in spans if min(b, hi) > max(a, lo)]


def subtract(
    spans: list[tuple[float, float]], minus: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    """`spans` (merged) with `minus` (merged) taken out."""
    out = []
    for a, b in spans:
        cur = a
        for c, d in minus:
            if d <= cur or c >= b:
                continue
            if c > cur:
                out.append((cur, c))
            cur = max(cur, d)
        if cur < b:
            out.append((cur, b))
    return out


def total(spans: list[tuple[float, float]]) -> float:
    return sum(b - a for a, b in spans)


def intersect(
    a: list[tuple[float, float]], b: list[tuple[float, float]]
) -> list[tuple[float, float]]:
    return subtract(a, subtract(a, b))


def read_waits(path: Path | None, lo: float, hi: float) -> dict[str, list[tuple[float, float]]]:
    """agent-job queue waits per agent id: [queued_at, started_at] from the host's history file."""
    out: dict[str, list[tuple[float, float]]] = {}
    if path is None:
        return out
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return out
    for line in lines[-20000:]:
        try:
            e = json.loads(line)
            a, b, who = float(e["queued"]), float(e["started"]), str(e["who"])
        except (ValueError, KeyError, TypeError):
            continue
        if b > lo and a < hi and b > a:
            out.setdefault(who, []).append((a, b))
    return out


def open_time(
    made: float, events: list[tuple[float, str]], now_t: float
) -> list[tuple[float, float]]:
    """When a card counted as work for its holder: from `made` to its first closing move, less each time it was parked (`submitted`)."""
    out, since = [], made
    parked = False
    for at, state in events:
        if state == "submitted" and not parked:
            out.append((since, at))
        parked, was = state == "submitted", parked
        if state in CLOSING:
            return out if was else [*out, (since, at)]
        if was and not parked:
            since = at
    return out if parked else [*out, (since, now_t)]


async def team_day(
    db: Database,
    team_id: str,
    day: datetime,
    *,
    now: datetime | None = None,
    waits: Path | None = None,
) -> dict[str, Any]:
    """Metrics of the UTC day starting at `day` (midnight) for the team's current members."""
    now_t = (now or datetime.now(UTC)).timestamp()
    lo = day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    hi = min(lo + 86400, now_t)
    members = [
        r["agent_id"]
        for r in await db.fetchall(
            "SELECT agent_id FROM team_members WHERE team_id=? AND removed_at IS NULL", (team_id,)
        )
    ]
    empty = {
        "day": datetime.fromtimestamp(lo, UTC).strftime("%Y-%m-%d"),
        "working_h": 0.0,
        "waiting_h": 0.0,
        "queued_h": 0.0,
        "live": 0,
        "agents": {},
    }
    if hi <= lo:
        return empty
    lo_iso = datetime.fromtimestamp(lo - 86400, UTC).isoformat()
    per_agent: dict[str, dict[str, float]] = {}
    waits_by = read_waits(waits, lo, hi)
    sum_w = sum_wait = sum_q = 0.0
    # the moves of all the team's cards in one read: the log has no index by card, so asking card by card reads it whole each time
    moved: dict[str, list[tuple[float, str]]] = {}
    for e in await db.fetchall(
        "SELECT target, at, json_extract(detail,'$.to') AS state FROM audit_log WHERE action IN ('task.stage','task.update','task.claim')"
        " AND target IN (SELECT message_id FROM tasks WHERE team_id=?) ORDER BY at, id",
        (team_id,),
    ):
        moved.setdefault(e["target"], []).append((_t(e["at"]), e["state"] or "working"))
    for agent in members:
        turns = [
            (_t(r["started_at"]), _t(r["ended_at"]) if r["ended_at"] else now_t)
            for r in await db.fetchall(
                "SELECT started_at, ended_at FROM agent_turns WHERE agent_id=? AND (ended_at IS NULL OR ended_at>=?)",
                (agent, lo_iso),
            )
        ]
        work = merge(clip(turns, lo, hi))
        cards = await db.fetchall(
            "SELECT t.message_id, m.created_at AS made FROM tasks t JOIN messages m ON m.id=t.message_id"
            " WHERE t.assignee_id=? AND t.team_id=?",
            (agent, team_id),
        )
        open_spans: list[tuple[float, float]] = []
        for c in cards:
            open_spans += open_time(_t(c["made"]), moved.get(c["message_id"], []), now_t)
        has_work = merge(clip(open_spans, lo, hi))
        wait = subtract(has_work, work)
        queued = intersect(wait, merge(clip(waits_by.get(agent, []), lo, hi)))
        per_agent[agent] = {
            "working_h": total(work) / 3600,
            "waiting_h": total(wait) / 3600,
            "queued_h": total(queued) / 3600,
        }
        sum_w, sum_wait, sum_q = sum_w + total(work), sum_wait + total(wait), sum_q + total(queued)
    live = (
        await db.fetchone(
            "SELECT COUNT(DISTINCT t.message_id) n FROM tasks t JOIN audit_log a ON a.target=t.message_id AND a.action='task.stage'"
            " WHERE t.team_id=? AND json_extract(a.detail,'$.to')='completed' AND a.at>=? AND a.at<?",
            (
                team_id,
                datetime.fromtimestamp(lo, UTC).isoformat(),
                datetime.fromtimestamp(lo + 86400, UTC).isoformat(),
            ),
        )
    )["n"]
    return {
        **empty,
        "working_h": round(sum_w / 3600, 1),
        "waiting_h": round(sum_wait / 3600, 1),
        "queued_h": round(sum_q / 3600, 1),
        "live": live,
        "agents": {a: {k: round(v, 1) for k, v in x.items()} for a, x in per_agent.items()},
    }


def line(m: dict[str, Any]) -> str:
    return f"{m['day']}: working {m['working_h']} h, waiting {m['waiting_h']} h (queued for a test {m['queued_h']} h), {m['live']} live"


async def team_days(
    db: Database,
    team_id: str,
    days: int = 7,
    *,
    now: datetime | None = None,
    waits: Path | None = None,
) -> list[dict[str, Any]]:
    t0 = (now or datetime.now(UTC)).replace(hour=0, minute=0, second=0, microsecond=0)
    return [
        await team_day(db, team_id, t0 - timedelta(days=i), now=now, waits=waits)
        for i in range(days)
    ]


async def digest_lines(
    db: Database, *, now: datetime | None = None, waits: Path | None = None
) -> list[str]:
    """The briefing: for each running team, yesterday's working vs waiting hours and features live (nothing for a team with none)."""
    t0 = (now or datetime.now(UTC)).replace(hour=0, minute=0, second=0, microsecond=0)
    out = []
    for t in await db.fetchall(
        "SELECT id, name FROM teams WHERE status IN ('running','paused') ORDER BY created_at, id"
    ):
        m = await team_day(
            db,
            t["id"],
            t0 - timedelta(days=1),
            now=now,
            waits=waits if waits is not None else waits_path(),
        )
        if m["working_h"] or m["waiting_h"] or m["live"]:
            out.append(f"time {t['name']}: " + line(m))
    return out
