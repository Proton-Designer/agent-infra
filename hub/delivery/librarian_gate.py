"""The librarian quota gate (TASK-227, Brain v2 §8.5), used when HUB_LIBRARIAN_GATE=1 instead of the 4-hour timer.

A pass runs only when ALL of these hold, checked in this order: there is work (the indexer reported changed notes since the last
pass); the plan quota allows it (the statusline's figures: 5-hour below 60%, weekly below 75%; see quota_block for old ones);
Ayman has been quiet for an hour (no message from him and no action of his in the audit log: an open console tab that only polls
does not count); and no pass is running or waiting. Anything unreadable is a "no". Every decision goes to a small log file that
`brain doctor` shows; a repeated identical decision is counted, not appended."""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub.console import timefmt
from hub.db.conn import Database
from hub_teams import accounts, librarian_gate_log, policies

log = logging.getLogger("hub.librarian")
FIVE_HOUR_MAX = 60.0
SEVEN_DAY_MAX = 75.0
FIVE_HOUR_S = 5 * 3600  # a 5-hour window that held an answer has ended at most this long after it
OWNER_IDLE_S = 3600
PASSES_A_DAY = 4
BUSY_FRESH_S = 600
# the indexer's report is a setting of its own and may be off for weeks: said once, not counted every few minutes
NEVER_REPORTED = "no work: the indexer's report is switched off or has never come"


@dataclass(frozen=True)
class Gate:
    usage_file: Path
    log_file: Path
    stale_s: float = 3600  # usage data older than this says nothing about now, unless its 5-hour window is still open


def quota_block(gate: Gate, now: datetime) -> str | None:
    """The figures are as old as the account's last answer, and only an answer brings new ones: a gate that asked for fresh ones
    would keep the librarian, whose pass is often the only thing that asks Claude, waiting for itself. So:
    - inside the reading's 5-hour window its figures are the least that is used, however old;
    - once that window has ended with no answer since, one pass may run on the weekly figure (under the limit, or its week over
      too: a new week begins at 0): the pass's own answer brings a fresh reading, and the gate closes again if that is too high.
    A figure that is not there is never room to spare, and with no reading at all the answer stays no."""
    # TWO-ACCOUNTS: moved to another account, the librarian spends that one's quota: its figures are in that folder
    moved = accounts.folder("librarian")
    u = policies.read_usage(moved / "usage-state.json" if moved else gate.usage_file)
    if u is None or (u.five_hour_pct is None and u.weekly_pct is None):
        return "no usage data"
    t = now.timestamp()
    age = t - u.captured_at
    resets = None if u.five_hour_pct is None else u.five_hour_resets_at
    ended = age >= FIVE_HOUR_S if resets is None else resets <= t
    if not ended:
        if u.five_hour_pct is None:
            return "5-hour quota not reported by Claude"
        if resets is None and age > gate.stale_s:
            return "usage data is stale"
        if u.five_hour_pct >= FIVE_HOUR_MAX:
            return f"5-hour quota at {u.five_hour_pct:.0f}% (limit {FIVE_HOUR_MAX:.0f}%)"
    if u.weekly_pct is None:
        return "weekly quota not reported by Claude"
    if ended and u.weekly_resets_at is not None and u.weekly_resets_at <= t:
        return None  # both windows of the last reading are over: its figures say nothing about now
    if u.weekly_pct >= SEVEN_DAY_MAX:
        return f"weekly quota at {u.weekly_pct:.0f}% (limit {SEVEN_DAY_MAX:.0f}%)"
    return None


async def cap_block(db: Database, now: datetime) -> str | None:
    """At most PASSES_A_DAY passes in 24 h, whatever is reported: what one costs of the plan is not yet measured."""
    since = (now - timedelta(hours=24)).astimezone(UTC).isoformat(timespec="milliseconds")
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM audit_log WHERE action='librarian.pass_due' AND at > ?",
        (since.replace("+00:00", "Z"),),
    )
    n = row["n"] if row else 0
    return (
        f"{n} passes in the last 24 hours already (at most {PASSES_A_DAY})"
        if n >= PASSES_A_DAY
        else None
    )


def _age_s(ts: str | None, now: datetime) -> float | None:
    if not ts:
        return None
    try:
        return (now - datetime.fromisoformat(ts.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return None


async def owner_block(db: Database, now: datetime) -> str | None:
    row = await db.fetchone(
        "SELECT MAX(at) AS at FROM (SELECT MAX(created_at) AS at FROM messages WHERE sender_id='ayman'"
        " UNION ALL SELECT MAX(at) FROM audit_log WHERE agent_id='ayman' AND action NOT LIKE '%deny%')"
    )
    age = _age_s(row["at"] if row else None, now)
    return "Ayman was active in the last hour" if age is not None and age < OWNER_IDLE_S else None


async def lock_block(db: Database, librarian: str, room: str, now: datetime) -> str | None:
    p = await db.fetchone(
        "SELECT status, heartbeat_at FROM presence WHERE agent_id=?", (librarian,)
    )
    age = _age_s(p["heartbeat_at"], now) if p else None
    if p and p["status"] == "busy" and age is not None and age < BUSY_FRESH_S:
        return "the librarian is busy"
    waiting = await db.fetchone(
        "SELECT 1 FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=?"
        " WHERE m.room_id=? AND m.sender_id='system' AND m.seq > mem.last_read_seq LIMIT 1",
        (librarian, room),
    )
    return "the previous pass has not been picked up" if waiting else None


async def decide(
    db: Database, gate: Gate, changed: int, librarian: str, room: str, now: datetime
) -> str | None:
    """None = run a pass; otherwise why not."""
    if changed <= 0:
        # when the indexer was last heard of stands there too: "no work" looked the same for a month in which it was never heard
        row = await db.fetchone("SELECT updated_at FROM hub_state WHERE key='librarian_changes'")
        if row is None:
            return NEVER_REPORTED
        last = timefmt.at12(row["updated_at"])
        return f"no work: no changed note reported since the last pass (last report of the indexer: {last})"
    try:
        return (
            await cap_block(db, now)
            or quota_block(gate, now)
            or await owner_block(db, now)
            or await lock_block(db, librarian, room, now)
        )
    except Exception as e:  # noqa: BLE001  unreadable = no
        log.warning("librarian gate could not decide: %s", type(e).__name__)
        return f"gate error: {type(e).__name__}"


def record(gate: Gate, blocked: str | None, changed: int, now: datetime) -> None:
    ts = now.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    path = Path(os.path.expanduser(str(gate.log_file)))
    rows: list[dict[str, Any]] = librarian_gate_log.read(path)
    decision, reason = (
        ("ran", f"{changed} notes changed") if blocked is None else ("skipped", blocked)
    )
    if blocked == NEVER_REPORTED and rows and rows[-1].get("reason") == NEVER_REPORTED:
        return
    if (
        rows
        and decision == "skipped"
        and rows[-1].get("decision") == decision
        and rows[-1].get("reason") == reason
    ):
        rows[-1] |= {"last_at": ts, "times": int(rows[-1].get("times", 1)) + 1}
    else:
        rows.append({"at": ts, "decision": decision, "reason": reason, "times": 1})
        log.info("librarian gate: %s: %s", decision, reason)
    try:
        librarian_gate_log.write(path, rows)
    except OSError as e:
        log.warning("librarian gate log not written: %s", type(e).__name__)
