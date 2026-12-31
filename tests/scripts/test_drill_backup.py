"""scripts/drill_backup.py + drill-backup.sh (TASK-060) on real SQLite files built with the hub's own migrations and
ops.backup.backup_sqlite; and the console backup chip reading the REAL layout (<data>/backups/hub). No live system."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ops import backup as bk
from ops.paths import layout

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("drill_backup", ROOT / "scripts" / "drill_backup.py")
assert SPEC is not None and SPEC.loader is not None
db = importlib.util.module_from_spec(SPEC)
sys.modules["drill_backup"] = db
SPEC.loader.exec_module(db)

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
TS = "2026-11-22T00:00:00.000Z"


def migrate_to(path: Path, upto: int | None = None) -> None:
    """A hub db built with the real migrator (optionally only the first migrations: an OLD database)."""
    from hub.db import migrate as m
    from hub.db.conn import Database

    async def go() -> None:
        d = await Database.open(str(path))
        try:
            if upto is None:
                await m.migrate(d)
            else:
                keep = m.MIGRATIONS_DIR
                files = [(v, p) for v, p in m._migration_files() if v <= upto]
                orig = m._migration_files
                m._migration_files = lambda: files  # type: ignore[assignment]
                try:
                    await m.migrate(d)
                finally:
                    m._migration_files = orig
                del keep
        finally:
            await d.conn.close()

    asyncio.run(go())


def fill(path: Path, n: int = 3) -> None:
    con = sqlite3.connect(path)
    for i in range(n):
        con.execute("INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES (?,?,?,?,?)", (f"a{i}", "claude_code", "permanent", "local", TS))  # fmt: skip
        con.execute("INSERT INTO rooms(id, kind, name, created_by, created_at) VALUES (?,?,?,?,?)", (f"r{i}", "channel", f"room{i}", "a0", TS))  # fmt: skip
        con.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,?,?,?)", (f"m{i}", f"r{i}", "a0", "text", "hi", TS))  # fmt: skip
        con.execute(
            "INSERT INTO tasks(message_id, state, updated_at) VALUES (?,?,?)",
            (f"m{i}", "submitted", TS),
        )
    con.commit()
    con.close()


@pytest.fixture
def rig(tmp_path):
    data = tmp_path / "data"
    lay = layout({"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(data)})
    lay.hub_db.parent.mkdir(parents=True)
    migrate_to(lay.hub_db)
    fill(lay.hub_db, 3)
    return lay


def take(lay, when=NOW - timedelta(hours=9)):
    return bk.backup_sqlite(lay.hub_db, lay.backups, now=when)


def run(lay, **kw):
    return db.drill(lay.backups, lay.hub_db, now=NOW, **kw)


def by(rows):
    return {n: (s, d) for n, s, d in rows}


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def test_a_good_backup_passes_every_check_and_the_live_db_is_untouched(rig):
    take(rig)
    before = (
        sha(rig.hub_db),
        rig.hub_db.stat().st_mtime_ns,
        sorted(p.name for p in rig.hub_db.parent.iterdir()),
    )
    got = by(run(rig))
    assert all(s == "PASS" for s, _ in got.values()), got
    assert {
        "newest",
        "integrity",
        "schema",
        "rows agents",
        "rows rooms",
        "rows messages",
        "rows tasks",
    } <= set(got)
    after = (
        sha(rig.hub_db),
        rig.hub_db.stat().st_mtime_ns,
        sorted(p.name for p in rig.hub_db.parent.iterdir()),
    )
    assert before == after  # read-only on production (no new -wal/-shm files either)
    assert (
        len(list(rig.backups.iterdir())) == 1
    )  # the backups dir gained nothing (the work happens in a temp dir)


def test_live_rows_added_after_the_backup_are_fine_but_a_backup_with_more_rows_than_live_fails(rig):
    take(rig)
    fill_more = sqlite3.connect(rig.hub_db)
    fill_more.execute(
        "INSERT INTO rooms(id, kind, name, created_by, created_at) VALUES ('rx','channel','later','a0',?)",
        (TS,),
    )
    fill_more.commit()
    fill_more.close()
    assert by(run(rig))["rows rooms"][0] == "PASS"  # backup 3 <= live 4
    con = sqlite3.connect(rig.hub_db)
    con.execute("DELETE FROM tasks")
    con.execute("DELETE FROM messages WHERE id='m2'")
    con.commit()
    con.close()
    got = by(run(rig))
    assert got["rows messages"][0] == "FAIL" and "MORE rows" in got["rows messages"][1]
    assert got["rows tasks"][0] == "FAIL"


def test_an_empty_backup_or_zero_rows_fail_but_tasks_may_be_zero_in_both(tmp_path):
    lay = layout({"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(tmp_path / "d")})
    lay.hub_db.parent.mkdir(parents=True)
    migrate_to(lay.hub_db)  # empty hub
    take(lay)
    got = by(db.drill(lay.backups, lay.hub_db, now=NOW))
    assert got["rows agents"][0] == "FAIL" and "0 rows" in got["rows agents"][1]
    assert got["rows tasks"][0] == "SKIP"
    fill(lay.hub_db, 2)  # live has rows, the backup has none
    got = by(db.drill(lay.backups, lay.hub_db, now=NOW))
    assert (
        got["rows agents"][0] == "FAIL" and "backup has 0 rows, live has 2" in got["rows agents"][1]
    )


def test_a_stale_backup_and_no_backup_at_all_fail(rig):
    take(rig, when=NOW - timedelta(hours=40))
    got = by(run(rig))
    assert got["newest"][0] == "FAIL" and "40." in got["newest"][1]
    assert by(run(rig, max_age_h=48))["newest"][0] == "PASS"
    empty = rig.backups.parent / "none"
    got = by(db.drill(empty, rig.hub_db, now=NOW))
    assert got["newest"][0] == "FAIL" and "no hub-" in got["newest"][1]


def test_the_newest_backup_by_name_is_the_one_tested(rig):
    take(rig, when=NOW - timedelta(hours=60))  # an old good one
    bad = take(rig, when=NOW - timedelta(hours=5))
    bad.write_bytes(b"not a database at all" * 50)  # the NEWEST is corrupt
    got = by(run(rig))
    assert got["integrity"][0] == "FAIL" and "newest" in got and "5.0 h" in got["newest"][1]


def test_an_older_schema_is_migrated_on_the_copy_and_passes_a_newer_one_fails(tmp_path):
    from hub.db import migrate as m

    top = max(v for v, _ in m._migration_files())
    assert top >= 2
    prev = max(
        v for v, _ in m._migration_files() if v < top
    )  # the migration numbers need not be contiguous
    lay = layout({"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(tmp_path / "d")})
    lay.hub_db.parent.mkdir(parents=True)
    old = tmp_path / "old.db"
    migrate_to(old, upto=prev)  # a database one migration behind
    fill(old, 2)
    migrate_to(lay.hub_db)
    fill(lay.hub_db, 3)
    bk.backup_sqlite(old, lay.backups, now=NOW - timedelta(hours=9))
    got = by(db.drill(lay.backups, lay.hub_db, now=NOW))
    assert got["schema"][0] == "PASS" and "applied to the copy" in got["schema"][1], got["schema"]
    # live is the OLD one, the backup the new one: restoring would be wrong
    lay2 = layout({"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(tmp_path / "d2")})
    lay2.hub_db.parent.mkdir(parents=True)
    migrate_to(lay2.hub_db, upto=prev)
    fill(lay2.hub_db, 3)
    bk.backup_sqlite(lay.hub_db, lay2.backups, now=NOW - timedelta(hours=9))
    got = by(db.drill(lay2.backups, lay2.hub_db, now=NOW))
    assert got["schema"][0] == "FAIL" and "NEWER" in got["schema"][1]
    # the production backup file itself is never migrated: only the temp copy is
    assert (
        sqlite3.connect(next(lay.backups.iterdir()))
        .execute("SELECT MAX(version) FROM schema_migrations")
        .fetchone()[0]
        == prev
    )


def test_a_migration_that_fails_on_the_copy_is_a_fail_not_a_crash(tmp_path, monkeypatch):
    from hub.db import migrate as m

    top = max(v for v, _ in m._migration_files())
    lay = layout({"HOME": str(tmp_path), "AGENT_INFRA_DATA": str(tmp_path / "d")})
    lay.hub_db.parent.mkdir(parents=True)
    old = tmp_path / "old.db"
    migrate_to(old, upto=top - 1)
    fill(old, 2)
    migrate_to(lay.hub_db)
    fill(lay.hub_db, 3)
    bk.backup_sqlite(old, lay.backups, now=NOW - timedelta(hours=9))

    def boom(copy):
        raise RuntimeError("syntax error")

    monkeypatch.setattr(db, "migrate_copy", boom)
    got = by(db.drill(lay.backups, lay.hub_db, now=NOW))
    assert got["schema"][0] == "FAIL" and "failed" in got["schema"][1]


def test_main_writes_pass_and_fail_evidence_files_and_a_dry_run_writes_nothing(
    rig, tmp_path, monkeypatch, capsys
):
    ev = tmp_path / "ev"
    monkeypatch.setenv("AGENT_INFRA_DATA", str(rig.data))
    monkeypatch.setenv("DRILL_EVIDENCE_DIR", str(ev))
    assert db.main(["--dry-run"]) == 0 and not ev.exists()
    assert "read-only" in capsys.readouterr().out
    bk.backup_sqlite(rig.hub_db, rig.backups)  # a fresh one (real clock)
    assert db.main(["--yes"]) == 0
    (f,) = ev.glob("drill-backup-*.txt")
    assert f.read_text().startswith("RESULT: PASS") and oct(f.stat().st_mode)[-3:] == "600"
    f.unlink()
    for p in rig.backups.iterdir():
        p.write_bytes(b"garbage")
    assert db.main([]) == 1
    (f,) = ev.glob("drill-backup-*.txt")
    assert f.read_text().startswith("RESULT: FAIL")


def test_the_shell_wrapper_runs_the_drill(rig, tmp_path):
    env = {
        **os.environ,
        "PYTHON": sys.executable,
        "AGENT_INFRA_DATA": str(rig.data),
        "DRILL_EVIDENCE_DIR": str(tmp_path / "ev"),
    }
    r = subprocess.run(
        [str(ROOT / "scripts" / "drill-backup.sh"), "--dry-run"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 0 and "PLAN" in r.stdout
    r = subprocess.run(
        [str(ROOT / "scripts" / "drill-backup.sh"), "--yes"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert r.returncode == 1 and "no hub-" in r.stdout  # no backup taken yet: FAIL


# ------------------------------------------------------------------ the console backup chip reads the real layout
def test_console_backup_chip_finds_backups_where_ops_writes_them(rig):
    from hub.console import service

    assert service.newest_backup(str(rig.hub_db)) is None  # nothing yet
    p = bk.backup_sqlite(rig.hub_db, rig.backups)
    assert service.backup_dir(str(rig.hub_db)) == rig.backups.resolve() or service.backup_dir(
        str(rig.hub_db)
    ).samefile(rig.backups)
    mt = service.newest_backup(str(rig.hub_db))
    assert mt is not None and abs(mt - p.stat().st_mtime) < 1
    # strays and partial files (even newer) are not backups
    (rig.backups / ".DS_Store").write_text("x")
    (rig.backups / ".hub-20260101T000000Z.db.partial").write_text("x")
    (rig.backups / "notes.txt").write_text("x")
    future = time.time() + 3600
    for n in (".DS_Store", ".hub-20260101T000000Z.db.partial", "notes.txt"):
        os.utime(rig.backups / n, (future, future))
    again = service.newest_backup(str(rig.hub_db))
    assert again is not None and abs(again - p.stat().st_mtime) < 1


def damage(path: Path, table: str) -> None:
    """Scribble over the table's first page, as a bad disk block would."""
    con = sqlite3.connect(path)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    page = con.execute("PRAGMA page_size").fetchone()[0]
    root = con.execute("SELECT rootpage FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
    con.close()
    with path.open("r+b") as f:
        f.seek((root - 1) * page)
        f.write(b"\x5a" * page)


def test_damage_in_the_live_db_that_no_row_count_touches_fails_the_drill(rig):
    con = sqlite3.connect(rig.hub_db)
    con.execute("CREATE TABLE zz_uncounted(x TEXT)")
    con.execute("INSERT INTO zz_uncounted VALUES ('x')")
    con.commit()
    con.close()
    good = take(rig)
    assert by(run(rig))["live"][0] == "PASS"
    damage(rig.hub_db, "zz_uncounted")
    got = by(run(rig))
    status, detail = got["live"]
    assert status == "FAIL", got
    assert "damaged" in detail and good.name in detail and "production.md" in detail
    assert got["integrity"][0] == "PASS"  # the backup itself is fine: it is what to restore from
