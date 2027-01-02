"""TASK-229: the standup digest. Plain counts from rows the hub already has, in a fixed order, no model and no message or task text:
the same data gives the same words, so a repeated read hits a prompt cache. For the owner and admins only (it spans every agent)."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import alive
from hub.brain import gaps
from hub.console import timefmt
from hub.console.home import is_test
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.delivery import channel_state, unread
from hub.gates import service as gates
from hub.machines import vitals
from hub.messages import attention, breaks, system_posts
from hub.messages import stats as comms_stats
from hub.rooms.errors import HubError
from hub.teams import blocked_clock, cardtruth, ledger, truth, waitmetrics

log = logging.getLogger("hub.digest")
MAX_CHARS = 6000
STATE_KEY = "digest_last_day"
_SINCE = re.compile(r"^(\d{1,3})([hd])$")


def parse_since(value: str) -> timedelta:
    m = _SINCE.match(value.strip().lower())
    if m is None or not 0 < int(m[1]) <= (720 if m[2] == "h" else 30):
        raise HubError(422, "since is <hours>h (up to 720h) or <days>d (up to 30d)")
    return timedelta(**{"hours" if m[2] == "h" else "days": int(m[1])})


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _has(db: Database, table: str) -> bool:
    row = await db.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))
    return row is not None


async def _counts(db: Database, sql: str, *args: Any) -> dict[str, int]:
    return {r["a"]: r["n"] for r in await db.fetchall(sql, args)}


async def collect(db: Database, since: str) -> list[dict[str, Any]]:
    """One row per agent that has something to report or was seen since `since`, ordered by team name then agent id."""
    done = await _counts(
        db,
        "SELECT assignee_id a, COUNT(*) n FROM tasks WHERE state='completed' AND updated_at >= ? GROUP BY 1",
        since,
    )
    doing = await _counts(
        db,
        "SELECT assignee_id a, COUNT(*) n FROM tasks t WHERE state='working' OR (state='review' AND NOT EXISTS (SELECT 1 FROM task_blockers b"
        " WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)) GROUP BY 1",
    )
    asking = await _counts(
        db, "SELECT assignee_id a, COUNT(*) n FROM tasks WHERE state='input_required' GROUP BY 1"
    )
    blocked: dict[str, list[str]] = {}
    for r in await db.fetchall(
        "SELECT t.assignee_id a, b.on_kind, b.on_id FROM task_blockers b JOIN tasks t ON t.message_id=b.task_id"
        " WHERE b.resolved_at IS NULL AND t.state NOT IN ('submitted','completed','failed','canceled') ORDER BY b.on_kind, b.on_id"
    ):
        blocked.setdefault(r["a"], []).append("Ayman" if r["on_kind"] == "owner" else r["on_id"])
    to_ack: dict[str, int] = {}
    unanswered: dict[str, int] = {}
    if await _has(db, "goal_deliveries"):  # TASK-210
        to_ack = await _counts(
            db,
            "SELECT d.agent_id a, COUNT(DISTINCT d.goal_id) n FROM goal_deliveries d JOIN goals g ON g.id=d.goal_id"
            " WHERE d.role='holder' AND d.pull_only=0 AND d.superseded=0 AND d.acked_at IS NULL AND g.status='active'"
            " AND d.event IN ('new','changed') GROUP BY 1",
        )
    if await _has(db, "goal_questions"):
        unanswered = await _counts(
            db,
            "SELECT q.asked_by a, COUNT(*) n FROM goal_questions q JOIN goals g ON g.id=q.goal_id"
            " WHERE q.answered_at IS NULL AND g.status='active' GROUP BY 1",
        )
    open_lines: dict[str, int] = {}
    if ledger.ON:  # TASK-243: counts only, never a line's words
        open_lines = await _counts(
            db,
            "SELECT t.assignee_id a, COUNT(*) n FROM task_ledger l JOIN tasks t ON t.message_id=l.task_id"
            " WHERE l.line_type='OPEN' AND l.superseded_by IS NULL AND t.state NOT IN ('failed','canceled')"
            " AND (t.state != 'completed' OR t.updated_at >= ?) GROUP BY 1",
            since,
        )
    for_owner = await _counts(
        db,
        "SELECT m.sender_id a, COUNT(*) n FROM members mb JOIN rooms r ON r.id=mb.room_id AND r.kind='dm'"
        " JOIN messages m ON m.room_id=mb.room_id AND m.seq > mb.last_read_seq AND m.sender_id != mb.agent_id"
        " WHERE mb.agent_id='ayman' GROUP BY 1",
    )
    seen = {
        r["agent_id"]: r["heartbeat_at"]
        for r in await db.fetchall("SELECT agent_id, heartbeat_at FROM presence")
    }
    ctx = {
        r["agent_id"]: r["ctx_pct"]
        for r in await db.fetchall("SELECT agent_id, ctx_pct FROM agent_context")
    }
    teams: dict[str, str] = {}
    for r in await db.fetchall(
        "SELECT m.agent_id, t.name FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.removed_at IS NULL AND t.status != 'archived' ORDER BY t.created_at, t.id"
    ):
        teams[r["agent_id"]] = r["name"]  # an agent in two teams is listed once, under the newer
    out = []
    for r in await db.fetchall(
        "SELECT id FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('human','system') ORDER BY id"
    ):
        a = r["id"]
        row = {
            "agent": a,
            "team": teams.get(a),
            "done": done.get(a, 0),
            "in_progress": doing.get(a, 0),
            "input_required": asking.get(a, 0),
            "blocked_on": blocked.get(a, []),
            "directives_to_ack": to_ack.get(a, 0),
            "questions_open": unanswered.get(a, 0),
            "unread_by_ayman": for_owner.get(a, 0),
            "open_ledger_lines": open_lines.get(a, 0),
            "last_seen": seen.get(a),
            "context_pct": None if ctx.get(a) is None else round(ctx[a]),
        }
        busy = any(
            row[k]
            for k in (
                "done",
                "in_progress",
                "input_required",
                "blocked_on",
                "directives_to_ack",
                "questions_open",
                "unread_by_ayman",
                "open_ledger_lines",
            )
        )
        if not is_test(a) and (busy or (row["last_seen"] or "") >= since):
            out.append(row)
    return sorted(out, key=lambda x: (x["team"] is None, (x["team"] or "").lower(), x["agent"]))


def _line(row: dict[str, Any]) -> str:
    parts = [f"done {row['done']}", f"doing {row['in_progress']}"]
    if row["blocked_on"]:
        who = ", ".join(sorted(set(row["blocked_on"])))
        parts.append(f"blocked {len(row['blocked_on'])} (on {who})")
    for key, label in (
        ("input_required", "needs input"),
        ("directives_to_ack", "directives to ack"),
        ("questions_open", "questions unanswered"),
        ("unread_by_ayman", "messages waiting for Ayman"),
        ("open_ledger_lines", "OPEN ledger lines"),
    ):
        if row[key]:
            parts.append(f"{label} {row[key]}")
    parts.append(f"seen {timefmt.at12(row['last_seen']) or 'never'}")
    if row["context_pct"] is not None:
        parts.append(f"context {row['context_pct']}%")
    return f"- {row['agent']}: " + "; ".join(parts)


def render(rows: list[dict[str, Any]], since: str, cap: int = MAX_CHARS, latency: str = "") -> str:
    total = {k: sum(r[k] for r in rows) for k in ("done", "in_progress", "unread_by_ayman")}
    lines = [
        "Hub digest",
        f"{len(rows)} agents; tasks done {total['done']}, in progress {total['in_progress']}, blocked "
        f"{sum(len(r['blocked_on']) for r in rows)}; messages waiting for Ayman {total['unread_by_ayman']}",
    ]
    team: str | None = ""
    size = sum(len(x) + 1 for x in lines)
    for i, row in enumerate(rows):
        add = [_line(row)]
        if row["team"] != team:
            add.insert(0, f"\n{row['team'] or 'No team'}")
        grown = size + sum(len(x) + 1 for x in add)
        if grown > cap - 100 - len(latency):  # room for the last line
            lines.append(
                f"... {len(rows) - i} more agents not shown (narrow with a team or an agent)"
            )
            break
        lines, size, team = lines + add, grown, row["team"]
    tail = [f"\n{latency}"] if latency else []
    return "\n".join([*lines, *tail, f"\n(since {timefmt.at12(since)})"])


async def went_on_cards(db: Database, since: str) -> dict[str, str]:
    """Cards that waited on Ayman and wait no longer by somebody else's word, not his: allowed (a block is a note, not a lock), but he hears
    of it, whichever way it was done: taken up again, parked or canceled."""
    rows = await db.fetchall(
        "SELECT target, json_extract(detail,'$.to') AS way FROM audit_log WHERE at >= ? AND agent_id NOT IN ('ayman','system')"
        " AND ((action='task.unblock' AND json_extract(detail,'$.on')='owner')"
        "  OR (action IN ('task.update','task.stage') AND json_extract(detail,'$.unblocked')='owner')) ORDER BY at, id",
        (since,),
    )
    return {r["target"]: {"submitted": " parked", "canceled": " canceled", "failed": " failed"}.get(r["way"], "") for r in rows}  # fmt: skip


async def went_on(db: Database, since: str) -> str:
    last = await went_on_cards(db, since)
    if not last:
        return ""
    ids = ", ".join(k + how for k, how in sorted(last.items())[:5]) + (", ..." if len(last) > 5 else "")  # fmt: skip
    return f"went on without you: {len(last)} cards that waited on you ({ids})"


def latency_line(by_kind: dict[str, dict[str, Any]]) -> str:
    parts = [f"{k} {v['p50_s']:g}/{v['p95_s']:g}" for k, v in by_kind.items() if v["read"]]
    return "read after, seconds p50/p95: " + ", ".join(parts) if parts else ""


async def build(
    db: Database,
    *,
    since: str = "24h",
    agent: str | None = None,
    team: str | None = None,
    at: datetime | None = None,
) -> dict[str, Any]:
    start = _iso((at or datetime.now(UTC)) - parse_since(since))
    rows = await collect(db, start)
    if agent:
        rows = [r for r in rows if r["agent"] == agent]
    if team:
        t = await db.fetchone(
            "SELECT name FROM teams WHERE (id=? OR lower(name)=lower(?)) AND status != 'archived'",
            (team, team),
        )
        if t is None:
            raise HubError(404, "no such team")
        rows = [r for r in rows if r["team"] == t["name"]]
    latency = latency_line(await comms_stats.read_latency(db, start))
    text = render(rows, start, latency=latency)
    if attention.ON and not agent and not team and (held := await attention.held_today(db, at)):
        text += f"\n{held} more held (over today's push limits)."  # TASK-244
    if not agent and not team and (alarms := await vitals.still_on(db, at)):
        text += f"\n{alarms}"  # told once when it began; here until it ends
    if gates.ON and not agent and not team:  # EVIDENCE-GATES: what the checks caught
        if line := gates.digest_line(await gates.counts(db, start)):
            text += f"\n{line}"
    if not agent and not team and (deaf := await unread.digest_line(db, at)):  # UNREAD-ALARM
        text += f"\n{deaf}"
    if not agent and not team and (line := await truth.digest_line(db, start)):  # PIPELINE-TRUTH
        text += f"\n{line}"
    if not agent and not team:
        if long := await breaks.digest_line(db, start):  # PAIR-LIMIT-PROGRESS
            text += f"\n{long}"
        for line in (await went_on(db, start), await blocked_clock.digest_line(db, start)):
            text += f"\n{line}" if line else ""
    if (
        not agent and not team and (held := await cardtruth.line(db, at))
    ):  # CARD-TRUTH B5: one line for the stopped teams
        text += f"\n{held}"
    if (
        not agent and not team and (bad := await channel_state.line(db, at))
    ):  # CHANNEL-PLUGIN: sessions that should have a channel
        text += f"\n{bad}"
    if (
        not agent and not team
    ):  # HUB-WAIT-METRICS: yesterday, per team: working vs waiting, features live
        for wait_line in await waitmetrics.digest_lines(db, now=at):
            text += f"\n{wait_line}"
    if not agent and not team:  # BRAIN-GAPS: at most once a week
        when = at or datetime.now(UTC)
        if line := await gaps.digest_line(db, when):
            text += f"\n{line}"
    return {"since": start, "agents": rows, "text": text}


# ------------------------------------------------------------------------------------------- the morning push (off by default)
async def post_daily(db: Database, state: Any, at: str, moment: datetime) -> bool:
    """Send Ayman his five lines (hub/delivery/morning) as a system DM, once per local day, at or after `at` (HH:MM). True when it was sent now."""
    day = moment.strftime("%Y-%m-%d")
    if moment.strftime("%H:%M") < at:
        return False
    sent = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (STATE_KEY,))
    if sent is not None and sent["value"] == day:
        return False  # the loop looks every minute: build nothing once it has gone
    from hub.delivery import morning  # it reads the console's own Needs-you list

    went = len(await went_on_cards(db, _iso(moment - timedelta(hours=24))))
    text = await morning.text(db, state, system_posts.OWNER, went, moment)
    async with db.write() as c:
        async with c.execute("SELECT value FROM hub_state WHERE key=?", (STATE_KEY,)) as cur:
            last = await cur.fetchone()
        if last is not None and last["value"] == day:
            return False
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (STATE_KEY, day, now()),
        )
        # to Ayman only, through the one owner path (the digest spans every agent, and every agent reads #ops)
        await system_posts.dispatch_owner(
            c, text, {"alert": "daily_digest"}, cls=attention.ACTIVITY, expires=False
        )
        await audit(c, None, "digest.posted", system_posts.OWNER_ROOM, None)
    return True


async def daily_loop(db: Database, state: Any, at: str, every_s: float = 60.0) -> None:
    while True:
        try:
            await post_daily(db, state, at, datetime.now().astimezone())
            alive.beat()
        except Exception:
            log.exception("daily digest failed")
        await asyncio.sleep(every_s)
