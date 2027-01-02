"""DB-GUARD and BACKUP-TOLD (phase 6, the half that only says): the copy is broken and the drill's alarm address must hear it,
through `ops run hub` and scripts/heartbeat.sh as the Mini runs them; each with its check switched off, which must turn red.

`ops run hub` ends in an exec of the LIVE port, which no setting changes: the drill runs it up to that exec and no further."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time

from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, row
from scripts.breakit.rows_files import ops

HEARD_S = 90.0  # the heartbeat runs every minute
# `ops run hub` as it is, with the exec at its end replaced by an exit; PLANT switches the check off
START = """import os, sys
def stop(*a):
    print("drill: stopped before the exec", file=sys.stderr)
    sys.exit(0)
os.execve = stop
if os.environ.get("DRILL_PLANT") == "no-check":
    from ops import dbguard
    dbguard.before_start = lambda *a, **k: ""
if os.environ.get("DRILL_PLANT") == "disk-full":
    import types
    from ops import dbrestore
    dbrestore.shutil.disk_usage = lambda p: types.SimpleNamespace(free=1)
from ops.__main__ import main
sys.exit(main(["run", "hub"]))
"""


def start_as_ops_does(c: copy.Copy, plant: str = "") -> str:
    done = subprocess.run(
        [sys.executable, "-c", START], cwd=c.root, env=c.env(**({"DRILL_PLANT": plant} if plant else {})),
        capture_output=True, text=True, timeout=120, check=False,
    )  # fmt: skip
    if done.returncode or "stopped before the exec" not in done.stderr:
        raise RuntimeError(
            f"`ops run hub` did not get to its exec: {done.returncode} {done.stderr[-400:]}"
        )
    return done.stderr


def _heard(c: copy.Copy, since: float, word: str) -> float | None:
    alarms = c.alarms
    assert alarms
    return copy.wait_for(lambda: any(word in body for _, body in alarms.since(since)), HEARD_S, 2)


def _forget_said(c: copy.Copy) -> None:
    """A row before this one may have said the same sentence: heartbeat.sh sends each only once."""
    for f in (c.data / "run" / "say").glob("*.txt"):
        f.unlink()
    for f in (c.data / "heartbeat").glob("said-*"):
        f.unlink()


def _damaged(c: copy.Copy, r: Result, plant: str) -> None:
    assert ops(c, "backup").returncode == 0
    c.stop_job("hub")
    _forget_said(c)
    keep = c.data / "hub.db.whole"
    con = sqlite3.connect(c.db)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    shutil.copy2(c.db, keep)
    with c.db.open("r+b") as f:
        f.seek(4096 * 3)
        f.write(os.urandom(min(c.db.stat().st_size - 4096 * 4, 4096 * 40)))
    t0 = time.time()
    try:
        line = [x for x in start_as_ops_does(c, plant).splitlines() if "DB-GUARD" in x]
        took = _heard(c, t0, "database is damaged")
        r.detected = "before the start: the look at the database" if line else "not by the start"
        r.recovered = "no: practice, nothing is put back (a person decides)"
        assert c.alarms
        heard = [body for _, body in c.alarms.since(t0) if "database is damaged" in body]
        r.says = (
            f"alarm address after {took:.0f} s: {heard[-1][:220]}"
            if heard
            else f"nothing in {HEARD_S:.0f} s"
        )
        r.colour = GREEN if took is not None else RED
        r.note = "green = told; it restores nothing by design"
    finally:
        for extra in ("-wal", "-shm"):
            c.db.with_name(c.db.name + extra).unlink(missing_ok=True)
        shutil.copy2(keep, c.db)
        _forget_said(c)


@row(
    "db-damaged-told",
    "database file",
    "the database damaged, then the hub started as `ops run hub` does",
)
def db_damaged_told(c: copy.Copy, r: Result) -> None:
    _damaged(c, r, "")


@row(
    "planted-no-db-check",
    "planted check",
    "the same with the look before the start off: must turn red",
)
def planted_no_db_check(c: copy.Copy, r: Result) -> None:
    _damaged(c, r, "no-check")


def _backup_twice(c: copy.Copy, r: Result, silent: bool) -> None:
    folder = c.data / "backups" / "hub"
    assert ops(c, "backup").returncode == 0
    _forget_said(c)
    os.chflags(folder, stat.UF_IMMUTABLE)
    t0 = time.time()
    try:
        for _ in range(2):
            time.sleep(1.1)  # the next file must have another name
            if silent:  # the same two runs with the note of a failure switched off
                done = subprocess.run(
                    [sys.executable, "-c", "import sys; from ops import backup; backup.failed = lambda *a: 0; from ops.__main__ import main; sys.exit(main(['backup']))"],
                    cwd=c.root, env=c.env(), capture_output=True, text=True, timeout=300, check=False,
                )  # fmt: skip
            else:
                done = ops(c, "backup")
            if not done.returncode:
                raise RuntimeError("the fault did not bite: the backup was written")
        took = _heard(c, t0, "backup has failed twice")
        r.detected = (
            "by the backup run itself, on the second failure in a row"
            if took is not None
            else "not told"
        )
        r.recovered = "the next night's run, if the cause is gone by then"
        r.says = (
            f"alarm address after {took:.0f} s"
            if took is not None
            else f"nothing in {HEARD_S:.0f} s"
        )
        r.colour = GREEN if took is not None else RED
        r.note = "the first failure goes to the hub team's lead (no such team on the copy)"
    finally:
        os.chflags(folder, 0)
        assert ops(c, "backup").returncode == 0  # a good run takes the word back
        _forget_said(c)


@row("backup-fails-told", "backups 03:15", "the backup fails twice in a row")
def backup_fails_told(c: copy.Copy, r: Result) -> None:
    _backup_twice(c, r, silent=False)


@row(
    "planted-no-backup-note",
    "planted check",
    "the same with the note of a failed backup off: must turn red",
)
def planted_no_backup_note(c: copy.Copy, r: Result) -> None:
    _backup_twice(c, r, silent=True)


# ------------------------------------------------------------------------------------------------ the restoring half (C4, C5)
def _rows_of(db) -> int:
    con = sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=10)
    try:
        if con.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
            return -1
        return int(con.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    except sqlite3.DatabaseError:
        return -1
    finally:
        con.close()


def _spoil(path, page: int = 3) -> None:
    with path.open("r+b") as f:
        f.seek(4096 * page)
        f.write(os.urandom(min(path.stat().st_size - 4096 * (page + 1), 4096 * 40)))


def _hurt(db, how: str) -> None:
    if how == "header":
        with db.open("r+b") as f:
            f.write(os.urandom(100))
    elif how == "empty":
        db.write_bytes(b"")
    elif how == "missing":
        db.unlink()
    else:
        _spoil(db)


def _restored(c: copy.Copy, r: Result, kind: str, word: str = "on") -> None:
    """Back up, stop the hub, damage the database, start it as `ops run hub` does with `HUB_AUTO_RESTORE` = `word`."""
    folder = c.data / "backups" / "hub"
    assert ops(c, "backup").returncode == 0
    good = sorted(folder.glob("hub-*.db"))[-1]
    if kind == "newest-bad":
        time.sleep(1.1)  # the next file must have another name
        assert ops(c, "backup").returncode == 0
        _spoil(sorted(folder.glob("hub-*.db"))[-1])
    want = _rows_of(good)
    c.stop_job("keeper")  # it would load the hub again in the middle
    c.stop_job("hub", note=False)
    keep, env_file = c.data / "hub.db.whole", c.data / "prod.env"
    before = env_file.read_text() if env_file.is_file() else None
    con = sqlite3.connect(c.db)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    shutil.copy2(c.db, keep)
    try:
        env_file.write_text(f"HUB_AUTO_RESTORE={word}\n")
        env_file.chmod(0o600)
        (c.data / "run" / "restore.json").unlink(missing_ok=True)
        _forget_said(c)
        _hurt(c.db, "page" if kind in ("newest-bad", "disk-full", "again") else kind)
        plant = "disk-full" if kind == "disk-full" else ""
        if kind == "again":
            start_as_ops_does(c)
            _hurt(c.db, "header")
        held = c.db.read_bytes() if c.db.is_file() else b""
        t0 = time.time()
        line = [x for x in start_as_ops_does(c, plant).splitlines() if "DB-RESTORE" in x]
        word_for = {"disk-full": "Everything is as it was", "again": "I stopped"}.get(
            kind, "put back by itself"
        )
        took = _heard(c, t0, word_for)
        assert c.alarms
        r.detected = line[-1][:200] if line else "not by the start"
        r.says = (
            f"after {took:.0f} s: " + [b for _, b in c.alarms.since(t0) if word_for in b][-1][:220]
            if took is not None
            else "; ".join(b for _, b in c.alarms.since(t0))[:220] or "nothing"
        )
        if kind in ("disk-full", "again"):
            same = c.db.read_bytes() == held
            r.recovered = "nothing changed, and told" if same else "the file was changed"
            r.colour = GREEN if same and took is not None else RED
            return
        got, aside = (
            _rows_of(c.db),
            [
                x
                for x in c.db.parent.glob("hub.db.damaged-*")
                if not x.name.endswith(("-wal", "-shm"))
            ],
        )
        c.start_hub(
            c.hub_command("scripts.breakit.faulty_hub"), DRILL_FAULT=str(c.root / "state" / "fault")
        )
        up = copy.wait_for(c.up, 120, 2)
        r.recovered = (
            f"{got} messages, as in the backup; the hub answers after {up:.0f} s; {len(aside)} damaged file(s) kept"
            if got == want and up is not None
            else f"{got} messages (backup: {want}); hub {'up' if up is not None else 'not up'}"
        )
        kept = len(aside) == (0 if kind == "missing" else 1)
        r.colour = GREEN if got == want and up is not None and took is not None and kept else RED
    finally:
        c.stop_job("hub", note=False)
        for extra in ("-wal", "-shm"):
            c.db.with_name(c.db.name + extra).unlink(missing_ok=True)
        for old in c.db.parent.glob("hub.db.damaged-*"):
            old.unlink()
        shutil.copy2(keep, c.db)
        (c.data / "run" / "restore.json").unlink(missing_ok=True)
        if before is None:
            env_file.unlink(missing_ok=True)
        else:
            env_file.write_text(before)
        _forget_said(c)
        c.start_hub(
            c.hub_command("scripts.breakit.faulty_hub"), DRILL_FAULT=str(c.root / "state" / "fault")
        )
        copy.wait_for(c.up, 120, 2)
        c.start_keeper()


for _kind, _broken in (
    ("page", "pages of the database overwritten"),
    ("header", "the database's first bytes overwritten"),
    ("missing", "the database file gone"),
    ("empty", "the database file empty"),
    ("newest-bad", "the database damaged, and the newest backup too"),
    ("disk-full", "the database damaged and no room for the copy"),
    ("again", "the database damaged again right after a restore"),
):
    row(f"db-restore-{_kind}", "database file", f"{_broken}, with HUB_AUTO_RESTORE=on")(
        lambda c, r, kind=_kind: _restored(c, r, kind)
    )


@row(
    "planted-no-db-restore",
    "planted check",
    "damaged pages with HUB_AUTO_RESTORE=off: must turn red",
)
def planted_no_db_restore(c: copy.Copy, r: Result) -> None:
    _restored(c, r, "page", "off")
