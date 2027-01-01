"""BACKUP-TOLD: the hub's own team lead hears of a failed backup once per run of failures; Ayman is not told from here."""

from __future__ import annotations

import json

import pytest

from hub.teams import backup_told
from tests.auth.conftest import hub  # noqa: F401


async def _dms(h) -> list[str]:
    rows = await h.db.fetchall(
        "SELECT m.body, x.agent_id FROM messages m JOIN rooms r ON r.id=m.room_id JOIN members x ON x.room_id=r.id"
        " WHERE r.kind='dm' AND x.agent_id != m.sender_id ORDER BY m.seq"
    )
    return [f"{r['agent_id']}: {r['body']}" for r in rows]


@pytest.mark.asyncio
async def test_the_lead_is_told_once_per_run_of_failures(hub, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "d"))
    path = tmp_path / "d" / "run" / "backup-fails.json"
    path.parent.mkdir(parents=True)
    st = hub.app.state

    def fail(n: int, since: str) -> None:
        path.write_text(json.dumps({"n": n, "since": since, "why": "not enough disk space"}))

    assert await backup_told.sweep(hub.db, st) is False  # nothing failed
    fail(1, "2027-01-01T09:15:00Z")
    assert await backup_told.sweep(hub.db, st) is False  # no such team here
    await hub.make("boss")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, lead_agent_id, created_at, created_by, updated_at)"
            " VALUES ('agent-hub', 'Agent Hub', 'mini', 'boss', '', 'ayman', '')"
        )
    assert await backup_told.sweep(hub.db, st) is True
    fail(2, "2027-01-01T09:15:00Z")
    assert await backup_told.sweep(hub.db, st) is False  # the same run
    fail(1, "2027-01-03T09:15:00Z")
    assert await backup_told.sweep(hub.db, st) is True  # a new one
    path.write_text("{")
    assert await backup_told.sweep(hub.db, st) is False
    got = await _dms(hub)
    assert len(got) == 2 and all(m.startswith("boss: The backup of the hub's database failed: not enough disk space.") for m in got)  # fmt: skip
