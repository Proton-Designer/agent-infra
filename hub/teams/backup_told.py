"""BACKUP-TOLD: a backup that failed is told to the lead of the hub's own team, once per run of failures (ops/backup.py counts them in
`<data>/run/backup-fails.json`). From the second failure in a row on, Ayman hears it from scripts/heartbeat.sh, not from here."""

from __future__ import annotations

import asyncio
from typing import Any

from hub.console.dod import _data_dir
from hub.db.conn import Database
from hub.db.util import now
from hub.teams import blockers, pipeline
from ops import backup

KEY = "backup_fail_told"
TEAM = "agent-hub"


async def sweep(db: Database, state: Any) -> bool:
    """True when the lead was told now."""
    path = _data_dir(state.settings) / "run" / "backup-fails.json"
    got = await asyncio.to_thread(backup.fails, path)
    since = str(got.get("since") or "")
    if not since:
        return False
    lead = await db.fetchone("SELECT lead_agent_id FROM teams WHERE id=?", (TEAM,))
    if lead is None or not lead["lead_agent_id"]:
        return False
    async with db.write() as c:  # claimed inside the write: told once, whoever looks
        cur = await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE"
            " SET value=excluded.value, updated_at=excluded.updated_at WHERE hub_state.value != excluded.value",
            (KEY, since, now()),
        )
        if cur.rowcount < 1:
            return False
    text = (
        f"The backup of the hub's database failed: {str(got.get('why') or 'no reason given')[:200]}. The older backups are still "
        "there. `scripts/prod.sh backup` tries again. If the next one fails too, Ayman is told."
    )
    return await pipeline._dm(db, state, blockers.HUB, lead["lead_agent_id"], text, {"kind": "backup_failed"})  # fmt: skip  # noqa: SLF001
