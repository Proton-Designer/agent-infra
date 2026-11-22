"""Token rotation reminder: a #ops system message when a permanent agent's live token is older than
`HUB_TOKEN_ROTATE_DAYS`, at most once a week per agent (every reminder is audited as `token.rotation_reminder`).

Constant text only (agent id and whole days; no token material). Expired tokens (incl. short-lived dashboard-login ones) are ignored. Rotate with `scripts/prod.sh hub token rotate <id>`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database
from hub.db.util import new_id

log = logging.getLogger("hub.rotation")
ACTION = "token.rotation_reminder"
REMIND_EVERY = timedelta(days=7)


def _ts(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def check_rotation(
    db: Database,
    notifier: Any | None,
    days: int,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[str]:
    """Post reminders for stale permanent-agent tokens; returns the agent ids reminded this pass."""
    if days <= 0:
        return []
    now = clock()
    cutoff, week_ago = _ts(now - timedelta(days=days)), _ts(now - REMIND_EVERY)
    # Per agent: the NEWEST live non-expiring token; a fresh rotation resets the age.
    rows = await db.fetchall(
        "SELECT a.id AS id, MAX(t.created_at) AS newest FROM agents a JOIN tokens t ON t.agent_id = a.id"
        " WHERE a.lifecycle = 'permanent' AND a.revoked_at IS NULL AND a.kind != 'system'"
        " AND t.revoked_at IS NULL AND (t.expires_at IS NULL OR t.expires_at > ?) GROUP BY a.id HAVING newest < ?",
        (_ts(now), cutoff),
    )
    reminded: list[str] = []
    for r in rows:
        if await db.fetchone(
            "SELECT 1 FROM audit_log WHERE action = ? AND target = ? AND at > ?",
            (ACTION, r["id"], week_ago),
        ):
            continue
        age = (now - datetime.fromisoformat(r["newest"].replace("Z", "+00:00"))).days
        text = (
            f"Token rotation due: the hub token of agent '{r['id']}' is {age} days old "
            f"(limit {days}). Rotate: scripts/prod.sh hub token rotate {r['id']}"
        )
        seq = None
        async with db.write() as c:
            cur = await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at)"
                " VALUES (?, 'room-ops', 'system', 'system', ?, ?, ?)",
                (new_id(), text, json.dumps({"alert": f"token-rotation:{r['id']}"}), _ts(now)),
            )
            seq = cur.lastrowid
            # same row shape as hub.db.audit.audit, but `at` comes from the injected clock
            await c.execute(
                "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
                (
                    new_id(),
                    _ts(now),
                    None,
                    ACTION,
                    r["id"],
                    json.dumps({"age_days": age, "limit_days": days, "ok": True}),
                ),
            )
        if notifier is not None and seq is not None:
            with contextlib.suppress(Exception):
                await notifier.publish("room-ops", seq, [])
        reminded.append(r["id"])
    return reminded


async def rotation_loop(db: Database, notifier: Any | None, days: int, interval_s: float) -> None:
    while True:
        try:
            await check_rotation(db, notifier, days)
        except Exception:
            log.exception("token rotation check failed")
        await asyncio.sleep(interval_s)
