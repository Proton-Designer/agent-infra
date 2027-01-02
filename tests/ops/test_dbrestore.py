"""A damaged database is put back from the newest whole backup before the hub starts, only when `HUB_AUTO_RESTORE` says `on`. It
replaces data, so what matters most is when it does nothing, and that nothing is ever deleted."""

from __future__ import annotations

import contextlib
import os
import shutil
import sqlite3
import time
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hub.db import owner
from ops import backup as bk
from ops import dbguard, dbrestore, hold, offnote
from ops.config import Site
from tests.ops.test_dbguard import break_it, make

T0 = datetime(2026, 12, 30, 18, 0, tzinfo=UTC)
NOW = (T0 + timedelta(days=2)).timestamp()


class Live:
    def __init__(self, tmp: Path) -> None:
        self.data = tmp / "d"
        self.db = self.data / "hub" / "hub.db"
        self.backups = self.data / "backups" / "hub"
        self.run = self.data / "run"
        make(self.db, 300)
        self.older = bk.backup_sqlite(self.db, self.backups, now=T0)
        make(self.db, 400)
        self.newest = bk.backup_sqlite(self.db, self.backups, now=T0 + timedelta(days=1))
        make(self.db, 412)

    def start(self, word: str | None = "on", now: float = NOW) -> str:
        return dbrestore.before_start(self.db, self.backups, self.run, self.data, word, now=now)

    def said(self, name: str = "restore") -> str:
        path = self.run / "say" / f"{name}.txt"
        return path.read_text() if path.exists() else ""

    def files(self) -> dict[str, bytes]:
        """Everything in the database's folder but the lock file, by name."""
        return {
            p.name: p.read_bytes()
            for p in self.db.parent.iterdir()
            if not p.name.endswith(".owner")
        }

    def untouched(self, before: dict[str, bytes]) -> bool:
        """The database and all that was beside it are byte for byte as before. A read-only look at a WAL database may leave its
        index (-shm) and an empty -wal behind: nothing else may be new."""
        now = self.files()
        new = set(now) - set(before)
        wal = f"{self.db.name}-wal"
        return (
            all(now.get(name) == body for name, body in before.items())
            and new <= {wal, f"{self.db.name}-shm"}
            and (wal not in new or now[wal] == b"")
        )


@pytest.fixture
def live(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "d"))
    monkeypatch.delenv("AGENT_INFRA_OFF_DIR", raising=False)
    return Live(tmp_path)


def count(db: Path) -> int:
    con = sqlite3.connect(db)
    try:
        assert con.execute("PRAGMA quick_check(1)").fetchone()[0] == "ok"
        return con.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
    finally:
        con.close()


def aside(live: Live) -> dict[str, bytes]:
    return {name: body for name, body in live.files().items() if ".damaged-" in name}


def hurt(live: Live, how: str) -> None:
    if how == "page":
        break_it(live.db, page=3)
    elif how == "header":
        with live.db.open("r+b") as f:
            f.write(os.urandom(100))
    elif how == "empty":
        live.db.write_bytes(b"")
    elif how == "missing":
        live.db.unlink()


@pytest.mark.parametrize("how", ["page", "header", "empty", "missing"])
def test_on_puts_back_the_newest_whole_backup_and_keeps_the_damaged_file(live, how):
    hurt(live, how)
    damaged = live.db.read_bytes() if live.db.exists() else None
    line = live.start()
    assert "put back" in line and live.newest.name in line
    assert count(live.db) == 400 and os.stat(live.db).st_mode & 0o777 == 0o600
    kept = aside(live)
    assert (
        ([v for k, v in kept.items() if not k.endswith(("-wal", "-shm"))] == [damaged])
        if damaged is not None
        else not kept
    )
    assert (
        "was put back by itself" in live.said()
        and "minutes" in live.said()
        and "/" not in live.said()
    )
    assert live.said("database") == "" and not list(live.db.parent.glob(".*restoring"))
    assert live.newest.exists() and live.older.exists()


def test_the_wal_and_shm_are_moved_with_the_damaged_file(live):
    hurt(live, "header")
    live.db.with_name("hub.db-wal").write_bytes(b"w" * 40)
    live.db.with_name("hub.db-shm").write_bytes(b"s" * 40)
    live.start()
    kept = aside(live)
    assert (
        sorted(k.split("Z")[-1] for k in kept) == ["", "-shm", "-wal"]
        and b"w" * 40 in kept.values()
    )
    assert not live.db.with_name("hub.db-wal").exists() and count(live.db) == 400


def test_what_is_lost_is_said_in_messages_and_minutes(live):
    with live.db.open("r+b") as f:
        f.seek(0)
        f.write(os.urandom(100))
    os.utime(live.db, (NOW, NOW))
    live.start()
    assert "an unknown number of messages and 1440 minutes" in live.said()


@pytest.mark.parametrize("word", [None, "", "practice", "On please"])
def test_practice_says_what_it_would_do_and_touches_nothing(live, word):
    hurt(live, "page")
    before = live.files()
    line = live.start(word)
    assert "(practice)" in line and live.newest.name in line
    assert "would be put back" in live.said("database") and "nothing was changed" in live.said(
        "database"
    )
    assert live.untouched(before) and not (live.run / "restore.json").exists()


def test_off_does_nothing_at_all(live):
    hurt(live, "page")
    before = live.files()
    assert (
        live.start("off") == ""
        and live.untouched(before)
        and live.said() == live.said("database") == ""
    )


def test_a_whole_database_and_a_first_start_are_left_alone(live, tmp_path):
    before = live.files()
    assert live.start() == "" and live.untouched(before)
    shutil.rmtree(live.backups)
    live.db.write_bytes(b"")
    assert (
        live.start() == "" and live.db.read_bytes() == b""
    )  # empty and no backup: what a first start makes
    live.db.unlink()
    assert live.start() == "" and not live.db.exists()


def test_a_look_that_cannot_tell_is_never_damage(live, monkeypatch):
    before = live.files()
    monkeypatch.setattr(dbguard, "state_of", lambda *a, **k: dbguard.CANNOT_TELL)
    assert live.start() == "" and live.untouched(before)


def test_one_look_alone_is_not_enough(live, monkeypatch):
    """The first look says damaged, the long check finds nothing: nothing is replaced."""
    real = dbguard.state_of
    monkeypatch.setattr(
        dbguard,
        "state_of",
        lambda p, *a, **k: dbguard.DAMAGED if p == live.db else real(p, *a, **k),
    )
    before = live.files()
    assert live.start() == "" and live.untouched(before)


def test_the_long_check_alone_is_not_enough(live, monkeypatch):
    """The first look finds nothing, the long check would (it also reads what the indexes say): nothing is replaced for that."""
    hurt(live, "page")
    real = dbguard.state_of
    monkeypatch.setattr(
        dbguard,
        "state_of",
        lambda p, *a, **k: dbguard.OK if p == live.db else real(p, *a, **k),
    )
    before = live.files()
    assert live.start() == "" and live.untouched(before)


def test_a_newer_backup_that_is_damaged_or_from_the_future_is_passed_over(live):
    break_it(live.newest)
    ahead = live.backups / f"hub-{datetime.fromtimestamp(NOW + 3600, UTC):%Y%m%dT%H%M%SZ}.db"
    shutil.copy2(live.older, ahead)
    hurt(live, "page")
    assert live.older.name in live.start() and count(live.db) == 300


def test_no_whole_backup_changes_nothing_and_says_so(live):
    break_it(live.newest)
    break_it(live.older)
    hurt(live, "page")
    before = live.files()
    assert "no backup of it is whole" in live.start() and live.untouched(before)


def test_without_room_everything_stays(live, monkeypatch):
    hurt(live, "page")
    before = live.files()
    use = namedtuple("use", "total used free")
    monkeypatch.setattr(dbrestore.shutil, "disk_usage", lambda p: use(10, 9, 1))
    assert "not enough disk space" in live.start() and live.untouched(before)
    assert "Everything is as it was" in live.said() and not (live.run / "restore.json").exists()


@pytest.mark.parametrize("fail_at", [1, 2, 3, 4])
def test_a_restore_that_fails_half_way_puts_every_file_back(live, monkeypatch, fail_at):
    hurt(live, "page")
    live.db.with_name("hub.db-wal").write_bytes(b"w")
    live.db.with_name("hub.db-shm").write_bytes(b"s")
    before = live.files()
    real, calls = os.rename, []

    def rename(a, b):
        calls.append(1)
        if len(calls) == fail_at:
            raise OSError("no")
        return real(a, b)

    got = dbrestore.pick(live.backups, NOW)
    assert got
    with pytest.raises(OSError):
        dbrestore.put_back(live.db, got, "X", rename=rename)
    assert live.untouched(before)


def test_damaged_again_within_a_day_stops_and_says_so(live):
    hurt(live, "page")
    live.start()
    hurt(live, "header")
    before = live.files()
    line = live.start(now=NOW + 3600)
    assert "I stopped" in line and "I stopped" in live.said() and live.untouched(before)
    assert "put back" in live.start(now=NOW + 90_000)  # another day


def test_never_during_a_deploy(live):
    hurt(live, "page")
    before = live.files()
    fd = hold.take(str(live.data))
    assert fd is not None
    try:
        assert "a deploy is at work" in live.start() and live.untouched(before)
    finally:
        os.close(fd)


def test_never_while_the_hub_is_switched_off_by_a_person_but_a_reloads_note_is_no_reason(live):
    hurt(live, "page")
    before = live.files()
    offnote.write(dbrestore.LABEL, "restoring by hand", None, os.getpid())
    assert "switched off on purpose" in live.start() and live.untouched(before)
    offnote.write(dbrestore.LABEL, "a reload", time.time() + 60, os.getpid())
    assert "put back" in live.start()


def test_never_in_the_middle_of_a_restore_by_hand(live):
    os.rename(live.db, live.db.with_name("hub.db.bad"))
    before = live.files()
    assert "somebody is putting a copy back" in live.start() and live.untouched(before)


def test_never_while_another_hub_has_the_database(live, monkeypatch):
    hurt(live, "page")
    before = live.files()
    monkeypatch.setattr(owner, "WAIT_S", 0)
    fd = owner.take(str(live.db), wait_s=0)
    try:
        assert "another hub" in live.start() and live.untouched(before)
    finally:
        os.close(fd)
    assert "put back" in live.start()  # and it let its own lock go each time


def test_the_hubs_start_asks_with_the_setting(live, monkeypatch, capsys):
    import ops.__main__ as m

    started = []
    monkeypatch.setattr(m, "load_site", lambda path, log: Site({"HUB_AUTO_RESTORE": "on"}, None))
    monkeypatch.setattr(m, "check_service", lambda *a: [])
    monkeypatch.setattr(m, "service_env", lambda *a: {})
    monkeypatch.setattr(m.os, "execve", lambda *a: started.append(a[1]))
    monkeypatch.setattr(m.os, "chdir", lambda p: None)
    hurt(live, "page")
    m.main(["run", "brain-mcp"])
    assert "DB-RESTORE" not in capsys.readouterr().err
    m.main(["run", "hub"])
    assert (
        "DB-RESTORE: put back" in capsys.readouterr().err
        and len(started) == 2
        and count(live.db) == 400
    )


@pytest.mark.parametrize(("word", "back"), [("on", True), ("practice", False), ("off", False)])
def test_a_missing_database_reaches_the_restore_though_the_start_check_refuses_it(
    live, monkeypatch, capsys, word, back
):
    import ops.__main__ as m

    started = []
    monkeypatch.setenv("AGENT_INFRA_FAIL_SLEEP", "0")
    monkeypatch.setattr(m, "load_site", lambda path, log: Site({"HUB_AUTO_RESTORE": word}, None))
    monkeypatch.setattr(m, "service_env", lambda *a: {})
    monkeypatch.setattr(m.os, "execve", lambda *a: started.append(a[1]))
    monkeypatch.setattr(m.os, "chdir", lambda p: None)
    for side in dbrestore.SIDES:
        Path(f"{live.db}{side}").unlink(missing_ok=True)
    code = m.main(["run", "hub"])  # the real start check
    said = capsys.readouterr().err
    assert (code == 0, bool(started), live.db.exists()) == (back, back, back), said
    assert ("DB-RESTORE" in said) is (word != "off")
    assert back or "hub database missing" in said


def test_the_sentence_says_that_what_was_taken_away_works_again(live):
    hurt(live, "page")
    live.start("practice")
    assert "taken away in that time would work again" in live.said("database")
    live.start()
    assert "taken away in that time works again" in live.said()
    assert len(live.said()) < 400  # the heartbeat sends the first 400 characters


def _short_an_index(db: Path) -> None:
    """An index with too few entries, every row still there: what a copy would only lose messages over."""
    con = sqlite3.connect(db)
    con.execute("CREATE INDEX by_body ON messages(body) WHERE seq > 10")
    con.commit()
    con.execute("PRAGMA writable_schema=ON")
    con.execute(
        "UPDATE sqlite_master SET sql='CREATE INDEX by_body ON messages(body)' WHERE name='by_body'"
    )
    con.commit()
    con.close()


def _misfill_an_index(db: Path) -> None:
    """An index with one entry for every row and the wrong value in it: a count of the entries finds nothing."""
    con = sqlite3.connect(db)
    con.execute("CREATE INDEX by_body ON messages(seq)")
    con.commit()
    con.execute("PRAGMA writable_schema=ON")
    con.execute(
        "UPDATE sqlite_master SET sql='CREATE INDEX by_body ON messages(body)' WHERE name='by_body'"
    )
    con.commit()
    con.close()


@pytest.mark.parametrize("hurt_index", [_short_an_index, _misfill_an_index])
def test_a_broken_index_alone_is_said_and_nothing_is_replaced(live, hurt_index):
    hurt_index(live.db)
    assert dbguard.state_of(live.db) == dbguard.DAMAGED  # both looks do call it damaged
    before = live.files()
    assert "index" in live.start() and live.untouched(before)
    assert "Every row is there, so nothing was replaced" in live.said("database")
    assert not (live.run / "restore.json").exists()


def test_a_broken_index_beside_a_broken_page_is_still_put_back(live):
    _short_an_index(live.db)
    hurt(live, "page")
    assert "put back" in live.start() and count(live.db) == 400


def _orphan_pages(db: Path) -> None:
    """Pages that nothing owns any more: integrity_check says so in lines of their own, beside the lines about an index."""
    con = sqlite3.connect(db)
    con.execute("CREATE INDEX spare ON messages(body)")
    con.commit()
    con.execute("PRAGMA writable_schema=ON")
    con.execute("DELETE FROM sqlite_master WHERE name='spare'")
    con.commit()
    con.close()


def test_one_line_about_an_index_does_not_spare_the_rest_of_the_damage(live):
    _short_an_index(live.db)
    _orphan_pages(live.db)
    with contextlib.closing(sqlite3.connect(live.db)) as con:
        said = [r[0] for r in con.execute("PRAGMA integrity_check(100)")]
    assert any("index by_body" in x for x in said) and any("never used" in x for x in said), said
    assert "put back" in live.start() and count(live.db) == 400
