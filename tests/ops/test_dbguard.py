"""The database is looked at before the hub starts: a damaged one is said, with the copy that would be used. Nothing is changed and
no start is held up. And a backup that fails is told, also from outside the hub."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ops import backup as bk
from ops import dbguard
from ops.__main__ import main as ops_main
from ops.paths import layout

T0 = datetime(2026, 12, 30, 18, 0, tzinfo=UTC)


def make(path: Path, n: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("CREATE TABLE IF NOT EXISTS messages(seq INTEGER PRIMARY KEY, body TEXT)")
    have = con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    con.executemany("INSERT INTO messages(body) VALUES (?)", [("SECRET " * 90,)] * (n - have))
    con.commit()
    con.close()


def break_it(path: Path, page: int = 3, pages: int = 20) -> None:
    with path.open("r+b") as f:
        f.seek(4096 * page)
        f.write(os.urandom(4096 * pages))


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "d"))
    monkeypatch.setenv("AGENT_INFRA_LOGS", str(tmp_path / "l"))
    lay = layout()
    make(lay.hub_db, 300)
    bk.backup_sqlite(lay.hub_db, lay.backups, now=T0)
    make(lay.hub_db, 400)
    bk.backup_sqlite(lay.hub_db, lay.backups, now=T0 + timedelta(days=1))
    make(lay.hub_db, 412)
    return lay


def before(lay) -> str:
    return dbguard.before_start(lay.hub_db, lay.backups, lay.data / "run")


def said(lay, name: str = "database") -> str:
    path = lay.data / "run" / "say" / f"{name}.txt"
    return path.read_text() if path.exists() else ""


def test_a_whole_database_says_nothing(live):
    assert before(live) == "" and said(live) == ""
    assert dbguard.look(live.hub_db, live.backups).state == dbguard.OK


def test_a_damaged_one_names_the_newest_whole_copy_and_changes_nothing(live):
    newest = bk.latest(live.backups)
    assert newest
    break_it(live.hub_db, page=60)  # the end of the table: what is lost cannot be counted for sure
    bytes_before = live.hub_db.read_bytes()
    word = before(live)
    assert "damaged" in word and newest.name in word and "Nothing was changed" in said(live)
    assert "SECRET" not in word + said(live) and "/" not in said(live)
    assert live.hub_db.read_bytes() == bytes_before and len(list(live.backups.iterdir())) == 2
    break_it(newest)  # the newest copy is bad too: the one before it
    found = dbguard.look(live.hub_db, live.backups)
    assert found.copy and found.copy != newest and found.made_at == T0
    break_it(found.copy)
    assert dbguard.look(live.hub_db, live.backups).copy is None
    assert "no backup of it is whole" in before(live)


def test_the_missing_messages_are_counted_where_they_can_be_read(live):
    con = sqlite3.connect(live.hub_db)
    con.execute("CREATE TABLE other(x TEXT)")
    con.executemany("INSERT INTO other VALUES (?)", [("y" * 900,)] * 200)
    con.commit()
    page = con.execute("SELECT MAX(pageno) FROM dbstat WHERE name='other'").fetchone()[0]
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    break_it(live.hub_db, page=page - 1, pages=1)  # only the other table is hurt
    found = dbguard.look(live.hub_db, live.backups)
    assert found.state == dbguard.DAMAGED and found.missing == 12
    assert "12 newer messages would be missing" in dbguard.sentence(found)


@pytest.mark.parametrize("cut", [0, 50, 4096 * 5 + 7])
def test_a_cut_file_or_no_database_at_all(live, cut):
    with live.hub_db.open("r+b") as f:
        f.truncate(cut)
    found = dbguard.look(live.hub_db, live.backups)
    assert found.state == dbguard.DAMAGED and found.copy is not None
    for copy in live.backups.iterdir():
        copy.unlink()
    state = dbguard.look(live.hub_db, live.backups).state
    assert state == (dbguard.DAMAGED if cut else dbguard.OK)  # empty = what a first start makes


def test_locked_slow_or_missing_is_cannot_tell_and_never_damaged(live, monkeypatch):
    held = sqlite3.connect(live.hub_db, isolation_level=None)
    held.execute("PRAGMA locking_mode=EXCLUSIVE")
    held.execute("BEGIN EXCLUSIVE")
    assert dbguard.look(live.hub_db, live.backups).state in (dbguard.OK, dbguard.CANNOT_TELL)
    held.close()
    con = sqlite3.connect(live.hub_db)
    con.executemany("INSERT INTO messages(body) VALUES (?)", [("x" * 2000,)] * 20_000)
    con.commit()
    con.close()
    assert dbguard.look(live.hub_db, live.backups, limit_s=0.0).state == dbguard.CANNOT_TELL
    live.hub_db.unlink()
    assert before(live) == "" and said(live) == ""  # the first start of all
    monkeypatch.setattr(dbguard, "look", lambda *a: 1 / 0)
    assert "itself failed" in before(live)  # and no error comes out of it


def test_a_repaired_database_takes_the_word_back(live):
    keep = live.hub_db.read_bytes()
    break_it(live.hub_db)
    before(live)
    assert said(live)
    live.hub_db.write_bytes(keep)
    assert before(live) == "" and said(live) == ""


def test_a_look_that_says_nothing_does_not_take_the_word_back(live, monkeypatch):
    break_it(live.hub_db)
    before(live)
    monkeypatch.setattr(dbguard, "state_of", lambda *a, **k: dbguard.CANNOT_TELL)
    assert "could not be checked" in before(live) and said(live)


def test_damaged_is_told_also_without_a_backups_folder(live):
    shutil.rmtree(live.backups)
    break_it(live.hub_db)
    assert "no copy" in before(live) and "no backup of it is whole" in said(live)


def test_the_hubs_start_looks_and_goes_on(live, monkeypatch, capsys):
    import ops.__main__ as m

    started = []
    monkeypatch.setattr(m, "load_prod_env", lambda path: {})
    monkeypatch.setattr(m, "check_service", lambda *a: [])
    monkeypatch.setattr(m, "service_env", lambda *a: {})
    monkeypatch.setattr(m.os, "execve", lambda *a: started.append(a[1]))
    monkeypatch.setattr(m.os, "chdir", lambda p: None)
    break_it(live.hub_db)
    ops_main(["run", "hub"])
    assert "DB-GUARD (practice)" in capsys.readouterr().err and len(started) == 1
    ops_main(["run", "brain-mcp"])
    assert "DB-GUARD" not in capsys.readouterr().err and len(started) == 2


def test_failed_backups_are_counted_and_the_second_is_for_ayman(live, capsys):
    break_it(live.hub_db)
    path = live.data / "run" / "backup-fails.json"
    assert ops_main(["backup"]) == 1
    first = json.loads(path.read_text())
    assert first["n"] == 1 and first["since"] and said(live, "backup") == ""
    assert ops_main(["backup"]) == 1
    second = json.loads(path.read_text())
    assert second["n"] == 2 and second["since"] == first["since"]
    assert "failed twice in a row" in said(live, "backup")
    assert str(live.data) not in path.read_text() + said(live, "backup")
    live.hub_db.unlink()
    make(live.hub_db, 5)
    assert ops_main(["backup"]) == 0
    assert not path.exists() and said(live, "backup") == ""
    capsys.readouterr()
