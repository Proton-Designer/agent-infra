"""078 (own addresses ask every time): the addresses that exist when it runs, Duet's old one among them, stay as they are."""

from __future__ import annotations

import shutil

import pytest

from hub.db import migrate as m
from hub.db.conn import Database
from hub.oauth import slots

pytestmark = pytest.mark.asyncio


async def test_the_addresses_from_before_078_are_let_in_as_before(tmp_path, monkeypatch):
    real = m.MIGRATIONS_DIR
    folder = tmp_path / "migrations"
    shutil.copytree(real, folder, ignore=shutil.ignore_patterns("078_*"))
    monkeypatch.setattr(m, "MIGRATIONS_DIR", folder)
    db = await Database.open(str(tmp_path / "hub.db"))
    try:
        await m.migrate(db)
        async with db.write() as c:
            await c.execute(
                "INSERT INTO agents(id, display_name, kind, lifecycle, trust_tier, created_at, scopes)"
                " VALUES ('old', 'Old', 'claude_app', 'permanent', 'public', '2026-11-21T00:00:00Z', '[]')"
            )
            await c.execute(
                "INSERT INTO cloud_slots(slug, display_name, kind, agent_id, created_at, bound_at)"
                " VALUES ('duet', 'Duet', 'claude_app', 'old', '2026-11-22T00:00:00Z', '2026-11-22T00:00:00Z')"
            )
        [mine] = real.glob("078_*.sql")
        shutil.copy(mine, folder)
        assert await m.migrate(db) == [78]
        slot = await slots.get(db, "duet")
        assert slot is not None and slot["owner_approves"] == 0
        assert not slots.needs_owner(slot, "claude_app")
        assert slots.needs_owner(slot, "chatgpt")
    finally:
        await db.close()
