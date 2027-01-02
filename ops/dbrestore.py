"""DB-GUARD, the restoring half: a damaged hub.db is replaced by the newest whole backup, before the hub starts.

`HUB_AUTO_RESTORE` in prod.env: `on` does it, `practice` (also when unset, or a word not known) says what it would do and touches
nothing, `off` does nothing at all.

It acts only when two different looks call the file damaged, the hub's owner lock is its own, no deploy is at work, nobody has
switched the hub off and nobody is putting a copy back by hand. The damaged file and its -wal and -shm are moved aside, never
deleted. Once a day at most: damaged again within the day, it stops and says so. Whatever fails leaves everything as it was."""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from ops import backup, dbguard, hold, offnote

OFF, PRACTICE, ON = "off", "practice", "on"
AGAIN_S = 86_400.0
SPARE = 200 * 2**20  # free disk left over after the copy
AHEAD_S = 300.0  # a clock a little fast is no backup from the future
DEEP_LIMIT_S = 120.0
HEADER = b"SQLite format 3\x00"
INDEX = "damaged in an index only"
# what integrity_check says when the rows are all there and only what is built from them is wrong: REINDEX mends that
_INDEX_ONLY = re.compile(
    r"(wrong # of entries in index |row \d+ missing from index |non-unique entry in index )"
)
SIDES = ("", "-wal", "-shm")
LABEL = "com.agent-infra.hub"


@dataclass
class Pick:
    copy: Path
    made_at: datetime


def mode(word: str | None) -> str:
    got = (word or "").strip().lower()
    return got if got in (OFF, ON) else PRACTICE


def _by_hand(db: Path) -> bool:
    """The runbook's restore moves the database to hub.db.bad and then installs a copy: between the two the file is missing."""
    return any(db.parent.glob(f"{db.name}.bad*"))


def damaged(db: Path, backups_there: bool) -> str:
    """ "" when this is not sure damage, else what is wrong. Two different looks must both say so."""
    if not db.exists():
        # no file, and the folder's own list agrees; a first start of all has no backup
        there = db.name in os.listdir(db.parent) if db.parent.is_dir() else True
        return "missing" if backups_there and not there else ""
    size = db.stat().st_size
    if size == 0:
        return "empty" if backups_there else ""
    if dbguard.state_of(db) != dbguard.DAMAGED:
        return ""
    # the second look: the file's own first bytes, and where those are right, the long check
    with db.open("rb") as f:
        if f.read(len(HEADER)) != HEADER:
            return "damaged at its start"
    try:
        with contextlib.closing(dbguard._open(db, DEEP_LIMIT_S)) as con:  # noqa: SLF001
            got = [str(r[0]) for r in con.execute("PRAGMA integrity_check(100)")]
    except sqlite3.DatabaseError as e:
        return "damaged inside" if dbguard._BROKEN.search(str(e)) else ""  # noqa: SLF001
    except OSError:
        return ""
    if not got or got == ["ok"]:
        return ""
    return INDEX if all(_INDEX_ONLY.match(line) for line in got) else "damaged inside"


def pick(backups: Path, now: float) -> Pick | None:
    """The newest backup that opens, is whole and is not dated after now."""
    for copy in reversed(backup.all_of(backups) if backups.is_dir() else []):
        at = backup.made_at(copy)
        if at is None or at.timestamp() > now + AHEAD_S:
            continue
        if copy.stat().st_size and dbguard.state_of(copy, copy=True) == dbguard.OK:
            return Pick(copy, at)
    return None


def _lost(db: Path, got: Pick, now: float) -> str:
    """In messages and minutes, up to the damaged file's last write."""
    until = db.stat().st_mtime if db.is_file() else now
    minutes = max(0, int((until - got.made_at.timestamp()) // 60))
    n = dbguard._since(got.copy, db) if db.is_file() else None  # noqa: SLF001
    many = "an unknown number of messages" if n is None else f"{n} messages"
    return f"{many} and {minutes} minutes"


def _when(at: datetime) -> str:
    local = at.astimezone()
    return f"{local:%b} {local.day}, {local.hour % 12 or 12}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'}"


def put_back(
    db: Path, got: Pick, stamp: str, rename: Callable[[Path, Path], object] = os.rename
) -> list[Path]:
    """The copy in place of the database; what was there is moved aside. Returns what was moved. On any failure nothing is."""
    size = got.copy.stat().st_size
    free = shutil.disk_usage(db.parent).free
    if free < 2 * size + SPARE:
        raise backup.BackupError(f"not enough disk space: {free // 2**20} MB free")
    tmp = db.with_name(f".{db.name}.restoring")
    tmp.unlink(missing_ok=True)
    moved: list[tuple[Path, Path]] = []
    try:
        with (
            got.copy.open("rb") as src,
            open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out,
        ):
            shutil.copyfileobj(src, out, 2**20)
            out.flush()
            os.fsync(out.fileno())
        if dbguard.state_of(tmp, copy=True) != dbguard.OK:
            raise backup.BackupError("the copy of the backup is not whole")
        for side in SIDES:
            here = db.with_name(db.name + side)
            if here.exists():
                aside = db.with_name(f"{db.name}.damaged-{stamp}{side}")
                if aside.exists():
                    raise backup.BackupError("a file moved aside has that name already")
                rename(here, aside)
                moved.append((here, aside))
        rename(tmp, db)
    except BaseException:
        for here, aside in reversed(moved):
            os.rename(aside, here)
        tmp.unlink(missing_ok=True)
        raise
    return [aside for _, aside in moved]


def _last(run_dir: Path) -> float:
    try:
        return float(json.loads((run_dir / "restore.json").read_text())["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0


def _note(run_dir: Path, now: float, got: Pick) -> None:
    run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = run_dir / f".restore.json.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump({"at": now, "backup": got.copy.name}, f)
    os.replace(tmp, run_dir / "restore.json")


def before_start(
    db: Path, backups: Path, run_dir: Path, data: Path, word: str | None, now: float | None = None
) -> str:
    """Called by `ops run hub` after the look. Returns the line for the log, "" when there is nothing to do. Never raises."""
    how = mode(word)
    if how == OFF:
        return ""
    try:
        return _consider(db, backups, run_dir, data, how, time.time() if now is None else now)
    except Exception as e:  # noqa: BLE001  the hub's start goes on whatever happens here
        text = "The hub's database is damaged, and putting back a backup failed. Everything is as it was."
        with contextlib.suppress(OSError):
            dbguard.say(run_dir, "restore", text)
        return f"DB-RESTORE: failed ({type(e).__name__}: {str(e)[:120]}); everything is as it was"


def _consider(db: Path, backups: Path, run_dir: Path, data: Path, how: str, now: float) -> str:
    copies = backups.is_dir() and bool(backup.all_of(backups))
    wrong = damaged(db, copies)
    if not wrong:
        return ""
    if wrong == INDEX:  # every row is there: a copy would lose the newest ones for nothing
        text = "An index of the hub's database is damaged. Every row is there, so nothing was replaced; it can be mended in place."
        dbguard.say(run_dir, "database", text)
        return f"DB-RESTORE: {text}"
    if hold.deploying(str(data)):
        return f"DB-RESTORE: the database is {wrong}, and a deploy is at work: nothing is done"
    note = offnote.read(LABEL)
    if note and note.get("until") is None:  # `prod.sh stop`; a reload's own short note is no reason
        return f"DB-RESTORE: the database is {wrong}, and the hub is switched off on purpose: nothing is done"
    if wrong == "missing" and _by_hand(db):
        return "DB-RESTORE: the database is missing beside a hub.db.bad: somebody is putting a copy back, nothing is done"
    # here, not at the top: `ops` runs the deploy, the backup and the way back, and must load when hub/ cannot
    from hub.db import owner

    try:
        lock = owner.take(str(db), wait_s=2.0)
    except owner.Taken as e:
        return f"DB-RESTORE: the database is {wrong}, and {e}: nothing is done"
    try:
        if not damaged(db, copies):  # looked again now that nothing else can write it
            return ""
        got = pick(backups, now)
        if got is None:
            text = (
                "The hub's database is damaged, and no backup of it is whole. Nothing was changed."
            )
            dbguard.say(run_dir, "database", text)
            return f"DB-RESTORE: {text}"
        lost = _lost(db, got, now)
        if now - _last(run_dir) < AGAIN_S:
            text = "The hub's database is damaged again within a day of a restore. I stopped: nothing more is put back by itself."
            dbguard.say(run_dir, "restore", text)
            return f"DB-RESTORE: {text}"
        if how == PRACTICE:
            text = (
                f"The hub's database is damaged. With automatic restore on, the backup of {_when(got.made_at)} would be put "
                f"back and {lost} would be lost; an agent or token taken away in that time would work again. "
                "This is practice: nothing was changed."
            )
            dbguard.say(run_dir, "database", text)
            return f"DB-RESTORE (practice): would put back {got.copy.name}; {lost} would be lost"
        stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%dT%H%M%SZ")
        moved = put_back(db, got, stamp)
        _note(run_dir, now, got)
        dbguard.say(run_dir, "database", "")  # the sentence of the look: overtaken
        text = (
            f"The hub's database was {wrong} and the backup of {_when(got.made_at)} was put back by itself. Lost: {lost}."
            + (" The damaged file is kept." if moved else "")
            + " An agent or token taken away in that time works again: take it away again."
        )
        dbguard.say(run_dir, "restore", text)
        return f"DB-RESTORE: put back {got.copy.name} ({lost} lost); moved aside: {', '.join(p.name for p in moved) or 'nothing'}"
    finally:
        os.close(lock)
