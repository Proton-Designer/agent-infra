"""047 rebuilds `rules` to widen its CHECK: every row, the unique index and the cascade must survive."""

from __future__ import annotations

import shutil

import pytest

from hub.db import migrate as m
from hub.db.conn import Database


async def test_the_rules_table_rebuild_keeps_rows_index_and_cascade(tmp_path, monkeypatch):
    old = tmp_path / "old"
    old.mkdir()
    for version, path in m._migration_files():
        if version < 47:
            shutil.copy(path, old)
    real = m.MIGRATIONS_DIR
    db = await Database.open(str(tmp_path / "hub.db"))
    try:
        monkeypatch.setattr(m, "MIGRATIONS_DIR", old)
        await m.migrate(db)
        before = [tuple(r) for r in await db.fetchall("SELECT * FROM rules ORDER BY id")]
        monkeypatch.setattr(m, "MIGRATIONS_DIR", real)
        assert 47 in await m.migrate(db)
        assert (
            before
            and [tuple(r) for r in await db.fetchall("SELECT * FROM rules ORDER BY id")] == before
        )
        add = (
            "INSERT INTO rules(id, ruleset_id, scope_kind, scope_id, rule_key, value, created_at, updated_at)"
            " VALUES (?,'at-work',?,'t:lead','no_push_main','true','x','x')"
        )
        async with db.write() as c:
            await c.execute(add, ("one", "team_role"))
        for row in (("two", "team_role"), ("three", "nope")):  # the unique index, the CHECK
            with pytest.raises(Exception, match="constraint"):
                async with db.write() as c:
                    await c.execute(add, row)
        async with db.write() as c:
            await c.execute("DELETE FROM rulesets WHERE id='at-work'")
        assert not await db.fetchall("SELECT 1 FROM rules WHERE ruleset_id='at-work'")
        assert not await db.fetchall("PRAGMA foreign_key_check")
    finally:
        await db.close()
