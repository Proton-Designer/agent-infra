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
