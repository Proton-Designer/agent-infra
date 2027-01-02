"""The migrated database, built once per test process and copied after that.

A new database takes 0.25 to 0.4 s to build from the migrations, and nearly every hub test builds one. The first build of a
process is the real `migrate()`; its result is kept in memory, and a later EMPTY database gets a copy by SQLite's backup. Anything
else goes to the real `migrate()`: a database that holds something already, migrations that a test replaced, and everything under
tests/db, which tests the migrations themselves."""

from __future__ import annotations

import sqlite3
from typing import Any

import pytest

from hub.db import migrate as real_module

REAL = real_module.migrate
_FILES, _DIR, _SPLIT = (
    real_module._migration_files,
    real_module.MIGRATIONS_DIR,
    real_module._split_sql,
)  # noqa: SLF001
_kept: sqlite3.Connection | None = None
_versions: list[int] = []


def _untouched() -> bool:
    return (
        real_module._migration_files is _FILES  # noqa: SLF001
        and real_module.MIGRATIONS_DIR == _DIR
        and real_module._split_sql is _SPLIT  # noqa: SLF001
    )


async def migrate(db: Any) -> list[int]:
    global _kept
    async with db.conn.execute("SELECT 1 FROM sqlite_master LIMIT 1") as cur:
        empty = await cur.fetchone() is None
    if not empty or not _untouched():
        return await REAL(db)
    if _kept is None:
        applied = await REAL(db)
        keep = sqlite3.connect(":memory:", check_same_thread=False)
        await db.conn.backup(keep)
        _kept, _versions[:] = keep, applied
        return applied
    await db.conn._execute(_kept.backup, db.conn._conn)  # noqa: SLF001 - copy INTO this connection, on its own thread
    return list(_versions)


@pytest.fixture(autouse=True)
def migrated_once(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if "db" in request.node.nodeid.split("/")[1:2]:  # tests/db
        return
    import hub.app
    import hub.cli

    for module in (real_module, hub.app, hub.cli):
        monkeypatch.setattr(module, "migrate", migrate)
