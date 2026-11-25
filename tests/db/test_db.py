import sqlite3

import pytest

from hub.db import migrate as mig
from hub.db.conn import Database
from hub.db.util import new_id, now


@pytest.fixture
async def db(tmp_path):
    d = await Database.open(str(tmp_path / "hub.db"))
    await mig.migrate(d)
    await mig.seed(d)
    yield d
    await d.close()


async def _msg(db, room="room-general", body="hello", sender="system", **kw):
    async with db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, body, created_at, data) "
            "VALUES (?,?,?,?,?,?)",
            (new_id(), room, sender, body, now(), kw.get("data")),
        )
        return cur.lastrowid


async def test_migrate_twice_is_noop(db):
    assert await mig.migrate(db) == []
    await mig.seed(db)
    rows = await db.fetchall("SELECT version FROM schema_migrations")
    assert [r["version"] for r in rows] == [v for v, _ in mig._migration_files()]
    assert len(await db.fetchall("SELECT 1 FROM rooms")) == 7  # + the hidden #selftest (TASK-186)
    assert len(await db.fetchall("SELECT 1 FROM members")) == 7


async def test_pragmas(db):
    assert (await db.fetchone("PRAGMA journal_mode"))[0] == "wal"
    assert (await db.fetchone("PRAGMA foreign_keys"))[0] == 1
    assert (await db.fetchone("PRAGMA busy_timeout"))[0] == 5000


async def test_seed_rooms_and_policies(db):
    rows = {
        r["name"]: r["post_policy"]
        for r in await db.fetchall("SELECT name, post_policy FROM rooms")
    }
    assert rows == {
        "#general": "all",
        "#announcements": "admins",
        "#ops": "all",
        "#brain-updates": "all",
        "#work-queue": "all",
        "#brain-inbox": "all",
        "#selftest": "all",
    }
    sysagent = await db.fetchone("SELECT kind, trust_tier FROM agents WHERE id='system'")
    assert (sysagent["kind"], sysagent["trust_tier"]) == ("system", "owner")


async def test_fts_finds_message_and_tracks_delete(db):
    await _msg(db, body="deploy the zebra pipeline")
    hit = await db.fetchall(
        "SELECT m.body FROM messages_fts f JOIN messages m ON m.seq=f.rowid "
        "WHERE messages_fts MATCH 'zebra'"
    )
    assert len(hit) == 1
    async with db.write() as c:
        await c.execute("DELETE FROM messages")
    assert (
        await db.fetchall("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'zebra'") == []
    )


async def test_seq_monotonic_never_reused(db):
    a, b = await _msg(db), await _msg(db)
    assert b > a
    async with db.write() as c:
        await c.execute("DELETE FROM messages WHERE seq=?", (b,))
    assert await _msg(db) > b  # AUTOINCREMENT: no reuse after delete


async def test_size_limits_and_fk(db):
    with pytest.raises(sqlite3.IntegrityError):
        await _msg(db, body="x" * 16385)
    with pytest.raises(sqlite3.IntegrityError):
        await _msg(db, data="x" * 65537)
    with pytest.raises(sqlite3.IntegrityError):
        await _msg(db, sender="nobody")


async def test_audit_log_append_only(db):
    async with db.write() as c:
        await c.execute("INSERT INTO audit_log(id, at, action) VALUES ('a', ?, 'x')", (now(),))
    with pytest.raises(sqlite3.DatabaseError):
        async with db.write() as c:
            await c.execute("UPDATE audit_log SET action='y'")
    with pytest.raises(sqlite3.DatabaseError):
        async with db.write() as c:
            await c.execute("DELETE FROM audit_log")


async def test_write_rolls_back_on_error(db):
    with pytest.raises(RuntimeError):
        async with db.write() as c:
            await c.execute("INSERT INTO audit_log(id, at, action) VALUES ('z', ?, 'x')", (now(),))
            raise RuntimeError
    assert await db.fetchone("SELECT 1 FROM audit_log WHERE id='z'") is None


def test_util():
    a, b = new_id(), new_id()
    assert len(a) == 26 and a != b
    assert now().endswith("Z")


async def test_retention_delete_cascades_acks_and_tasks(db):
    seq = await _msg(db, body="task: zebra")
    row = await db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,))
    assert row is not None
    mid = row["id"]
    async with db.write() as c:
        await c.execute(
            "INSERT INTO acks(message_id, agent_id, at) VALUES (?, 'system', ?)", (mid, now())
        )
        await c.execute("INSERT INTO tasks(message_id, updated_at) VALUES (?, ?)", (mid, now()))
        await c.execute("DELETE FROM messages WHERE id=?", (mid,))  # retention-style delete
    assert await db.fetchall("SELECT 1 FROM acks") == []
    assert await db.fetchall("SELECT 1 FROM tasks") == []
    assert (
        await db.fetchall("SELECT rowid FROM messages_fts WHERE messages_fts MATCH 'zebra'") == []
    )


async def test_a_missing_lower_numbered_migration_is_applied_not_skipped(
    tmp_path, monkeypatch, caplog
):
    import logging

    every = mig._migration_files()
    assert [v for v, _ in every][-3:] == [3, 4, 5] or len(every) >= 5
    without4 = [(v, p) for v, p in every if v != 4]
    d = await Database.open(str(tmp_path / "gap.db"))
    try:
        monkeypatch.setattr(
            mig, "_migration_files", lambda: without4
        )  # a db that has 001-003 and 005
        applied = await mig.migrate(d)
        assert 4 not in applied and 5 in applied
        assert not await d.fetchall("SELECT name FROM sqlite_master WHERE name='email_out'")
        monkeypatch.undo()  # the branch carrying 004 is merged: the migrator runs again
        with caplog.at_level(logging.WARNING, logger="hub.migrate"):
            assert await mig.migrate(d) == [4]
        assert any("out-of-order" in r.message for r in caplog.records)  # loud
        assert await d.fetchall("SELECT name FROM sqlite_master WHERE name='email_out'")
        assert [
            r["version"]
            for r in await d.fetchall("SELECT version FROM schema_migrations ORDER BY version")
        ] == [v for v, _ in every]
        assert await mig.migrate(d) == []
    finally:
        await d.close()


async def test_a_failing_migration_raises_and_leaves_no_partial_record(tmp_path, monkeypatch):
    bad = tmp_path / "999_bad.sql"
    bad.write_text("CREATE TABLE ok_t(id INTEGER);\nINSERT INTO no_such_table VALUES (1);\n")
    d = await Database.open(str(tmp_path / "bad.db"))
    try:
        real = mig._migration_files()
        monkeypatch.setattr(mig, "_migration_files", lambda: [*real, (999, bad)])
        with pytest.raises(sqlite3.Error):
            await mig.migrate(d)
        assert not await d.fetchall("SELECT 1 FROM schema_migrations WHERE version=999")
        assert not await d.fetchall(
            "SELECT name FROM sqlite_master WHERE name='ok_t'"
        )  # rolled back
    finally:
        await d.close()
