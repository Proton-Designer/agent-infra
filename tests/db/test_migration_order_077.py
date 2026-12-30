"""PAIR-LIMIT-PROGRESS takes number 077 (another branch holds 076): both orders of arrival migrate."""

from __future__ import annotations

import shutil

import pytest

from hub.db import migrate as m
from hub.db.conn import Database

pytestmark = pytest.mark.asyncio


async def test_a_database_at_075_takes_077_and_a_076_that_arrives_later(tmp_path, monkeypatch):
    real = m.MIGRATIONS_DIR
    folder = tmp_path / "migrations"
    shutil.copytree(m.MIGRATIONS_DIR, folder, ignore=shutil.ignore_patterns("076_*", "077_*"))
    monkeypatch.setattr(m, "MIGRATIONS_DIR", folder)
    db = await Database.open(str(tmp_path / "hub.db"))
    try:
        await m.migrate(db)  # at 075
        [mine] = real.glob("077_*.sql")
        shutil.copy(mine, folder)
        assert await m.migrate(db) == [77]
        (folder / "076_later.sql").write_text("CREATE TABLE later_076 (x TEXT);\n")
        assert await m.migrate(db) == [76]
        assert await db.fetchone("SELECT card_event FROM messages LIMIT 1") is None
        assert await db.fetchone("SELECT 1 FROM sqlite_master WHERE name='loop_breaks'")
    finally:
        await db.close()
