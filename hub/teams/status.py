"""TASK-196: what a team's status LABEL says, derived in one place (card, team page, tests).

`teams.status` only says what the host was asked to do; it never said whether anyone is working. The label combines it with the members'
reported states: Working (running, at least one member busy), Idle (running, nobody busy), Paused (manual by the console or the lead,
or the usage limit; with the reason and, for usage, when it resumes), plus Provisioning / Stopped / Failed / Archived as they are."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

from hub.db.conn import Database
from hub.db.util import now

PAUSE_KEY = "team_pause:"
TIPS = {
    "provisioning": "Being set up: identities, charter and sessions are being created.",
    "working": "Running, and at least one member is busy right now.",
    "idle": "Running, but every member is idle: nobody is working on anything right now.",
    "signed_out": "Signed out: its Claude account needs a new sign-in. Messages wait; it carries on by itself after you have signed in.",
    "paused": "Paused: members checkpointed and stopped; nothing runs until it is resumed (or, for a usage pause, until the limit resets).",
    "stopped": "Stopped: the sessions are shut down. Start brings every member back where it left off.",
    "down": "Down: the machine this team runs on is asleep, off or unreachable. Nothing is lost: it carries on when the machine is back.",
    "failed": "Setup or a lifecycle step failed. See the team page for the failing step.",
    "archived": "Archived: kept for the record, nothing runs.",
}
LABELS = {k: k.capitalize().replace("_", " ") for k in TIPS}
WORKING_STATES = ("busy", "compacting")


def derive(
    status: str,
    member_states: list[str],
    pause: dict[str, Any] | None = None,
    down: dict[str, Any] | None = None,
    signed_out: str = "",
) -> dict[str, Any]:
    """{key, label, tip, reason, resumes_at (ISO or None)} for a team status + its members' reported states + the host's pause note.
    `signed_out`: "all" or "some" of it (console/claude_view.teams_out)."""
    key = status if status in TIPS else "idle"
    reason, resumes_at = "", None
    p = pause or {}
    if status == "running":
        if member_states and all(s == "paused" for s in member_states):
            key = "paused"  # every member reports paused: a usage pause the host applied itself
            reason = str(p.get("reason") or "usage limit")
        elif signed_out == "all":
            key = "signed_out"
        elif any(s in WORKING_STATES for s in member_states):
            key = "working"
        else:
            key = "signed_out" if signed_out else "idle"
    elif status == "paused":
        reason = str(p.get("reason") or "paused")
    if key == "paused":
        ra = p.get("resume_at")
        if isinstance(ra, int | float) and ra > 0:
            resumes_at = datetime.fromtimestamp(ra, UTC).isoformat(timespec="seconds")
        if reason == "manual":
            reason = "paused by Ayman or the team lead (stays paused until resumed)"
    if down and status == "provisioning":  # its first run waits for the machine: say so
        reason = f"starts when the {down['label']} wakes"
    if down and status in (
        "running",
        "paused",
    ):  # a stopped team is stopped wherever its machine is
        return {
            "key": "down",
            "label": "Down",
            "tip": TIPS["down"],
            "reason": f"{down['label']} asleep or offline",
            "resumes_at": None,
            "since": down.get("since"),
        }
    tip = TIPS[key]
    if key == "paused" and reason:
        tip = f"Paused: {reason}." + (
            " Resumes by itself when the limit resets." if resumes_at else ""
        )
    return {
        "key": key,
        "label": LABELS[key],
        "tip": tip,
        "reason": reason,
        "resumes_at": resumes_at,
    }


async def load_pause(db: Database, team_id: str) -> dict[str, Any] | None:
    r = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (PAUSE_KEY + team_id,))
    if r is None:
        return None
    try:
        v = json.loads(r["value"])
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


async def store_pause(c: Any, team_id: str, pause: Any, by: str) -> None:
    """On an open write transaction: remember the host's pause note for this team, or forget it (pause is None / not a dict)."""
    key = PAUSE_KEY + team_id
    if not isinstance(pause, dict):
        await c.execute("DELETE FROM hub_state WHERE key=?", (key,))
        return
    ra = pause.get("resume_at")
    val = json.dumps(
        {
            "reason": str(pause.get("reason") or "")[:120],
            "resume_at": float(ra) if isinstance(ra, int | float) and ra > 0 else None,
        }
    )
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (key, val, now(), by),
    )
