"""TASK-211 / TASK-210 F12: who may be given a directive. ONE rule, used by the console's picker and by the service's own check,
so the list and the server never disagree. No console imports here.

Decided from the agents table, never from what a name looks like:
  * not revoked, not past its expiry;
  * an AI agent: not the owner, the voice or the hub itself, not a background service (hub/agents/services.py);
  * able to take work at all (the hub:tasks scope);
  * not a throw-away identity: a session or ephemeral lifecycle only while it is a member of a team that is not archived."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from hub.agents import services
from hub.db.conn import Database

NOT_AGENTS = frozenset({"human", "voice", "system"})
THROW_AWAY = frozenset({"session", "ephemeral"})
# the columns assignable_agent() reads, for a query on `agents a`
COLUMNS = "a.id, a.kind, a.lifecycle, a.scopes, a.expires_at, a.revoked_at"


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _scopes(raw: Any) -> set[str]:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return set(value or [])
    except (ValueError, TypeError):
        return set()


def assignable_agent(row: Mapping[str, Any], in_team: bool, now: datetime | None = None) -> bool:
    """`row`: an agents row (COLUMNS). `in_team`: a current member of a team that is not archived."""
    now = now or datetime.now(UTC)
    if row["revoked_at"] or (row["expires_at"] and row["expires_at"] <= _iso(now)):
        return False
    if row["kind"] in NOT_AGENTS or services.is_service(row["id"]):
        return False
    if "hub:tasks" not in _scopes(row["scopes"]):
        return False
    return in_team or row["lifecycle"] not in THROW_AWAY


async def is_assignable(db: Database, agent_id: str, now: datetime | None = None) -> bool:
    """The same rule for one id (an unknown id is not assignable)."""
    row = await db.fetchone(f"SELECT {COLUMNS} FROM agents a WHERE a.id=?", (agent_id,))
    if row is None:
        return False
    member = await db.fetchone(
        "SELECT 1 FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.agent_id=? AND m.removed_at IS NULL AND t.status!='archived'",
        (agent_id,),
    )
    return assignable_agent(dict(row), member is not None, now)
