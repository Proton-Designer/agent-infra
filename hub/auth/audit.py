"""Append-only audit log writer (the table is the log; no log file)."""

from __future__ import annotations

import json
from typing import Any

import aiosqlite

from hub.db.util import new_id, now


async def audit(
    conn: aiosqlite.Connection,
    agent_id: str | None,
    action: str,
    target: str | None = None,
    detail: dict[str, Any] | None = None,
) -> None:
    """Write one audit row inside the caller's transaction. Never put tokens in `detail`."""
    await conn.execute(
        "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
        (new_id(), now(), agent_id, action, target, json.dumps(detail) if detail else None),
    )
