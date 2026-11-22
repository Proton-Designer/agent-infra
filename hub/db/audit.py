"""Append-only audit log writer (docs/50-security.md section 9)."""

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
    ok: bool = True,
) -> None:
    """Insert one audit row on an open write transaction."""
    payload = dict(detail or {})
    payload["ok"] = ok
    await conn.execute(
        "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
        (new_id(), now(), agent_id, action, target, json.dumps(payload, default=str)),
    )
