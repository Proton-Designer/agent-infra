"""hub.db backups: SQLite's online backup API (consistent with WAL, no stopping the hub), the copy
checked with integrity_check and written 0600; the newest ones and one per day are kept."""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

PATTERN = re.compile(r"^hub-(\d{8}T\d{6}Z)\.db$")
KEEP_NEWEST = 6  # every deploy makes one: these are the way back from the last few
KEEP_DAYS = 14  # and the newest of each day, or a day of many deploys pushes the older nights out


class BackupError(Exception):
    pass


def backup_sqlite(src: Path, dest_dir: Path, *, now: datetime | None = None) -> Path:
    if not src.is_file():
        raise BackupError("source database not found")
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)
    size, free = src.stat().st_size, shutil.disk_usage(dest_dir).free
    if free < 2 * size:
        raise BackupError(
            f"not enough disk space: {free // 2**20} MB free, twice the database ({2 * size // 2**20} MB) is needed"
        )
    stamp = (now or datetime.now(UTC)).strftime("%Y%m%dT%H%M%SZ")
    final = dest_dir / f"hub-{stamp}.db"
    tmp = dest_dir / f".hub-{stamp}.db.partial"
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)  # born 0600
    os.close(fd)
    try:
        s = sqlite3.connect(f"{src.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
        d = sqlite3.connect(tmp)
        try:
            s.backup(d)
            ok = d.execute("PRAGMA integrity_check").fetchone()
        finally:
            d.close()
            s.close()
        if not ok or ok[0] != "ok":
            raise BackupError("integrity_check failed on the copy")
        os.chmod(tmp, 0o600)
        os.replace(tmp, final)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return final


def _ours(dest_dir: Path) -> list[Path]:
    """Our backups, oldest first."""
    return sorted((p for p in dest_dir.iterdir() if PATTERN.match(p.name)), key=lambda p: p.name)


def _made_at(p: Path) -> datetime | None:
    try:
        return datetime.strptime(p.name, "hub-%Y%m%dT%H%M%SZ.db").replace(tzinfo=UTC)
    except ValueError:  # digits that are no date
        return None


def _kept(mine: list[Path], now: datetime) -> set[Path]:
    """The newest KEEP_NEWEST, and the newest of each of the last KEEP_DAYS local days that have one. Days are counted among the
    copies, not back from today: a wrong clock or weeks switched off cost no copy. One dated after now, or with no date that can be
    read, is kept and not counted."""
    past = [(p, at) for p in mine if (at := _made_at(p)) and at <= now]
    of_day = {at.astimezone().date(): p for p, at in past}  # the later one wins
    newest = {p for p, _ in past[-KEEP_NEWEST:]}
    daily = {of_day[d] for d in sorted(of_day)[-KEEP_DAYS:]}
    return {*mine} - {p for p, _ in past} | newest | daily


def rotate(dest_dir: Path, keep: int | None = None, *, now: datetime | None = None) -> list[Path]:
    """Delete the backups `_kept` does not name; with `keep` (by hand) all but the newest `keep`. The newest always survives and
    only files named like ours are ever touched. Stale `.partial` files from killed runs go too."""
    for p in dest_dir.glob(".hub-*.db.partial"):
        if time.time() - p.stat().st_mtime > 86400:
            p.unlink(missing_ok=True)
    mine = _ours(dest_dir)
    if keep is None:
        stay = _kept(mine, now or datetime.now(UTC)) | {*mine[-1:]}
    else:
        stay = {*mine[-max(1, keep) :]}
    gone = [p for p in mine if p not in stay]
    for p in gone:
        p.unlink()
    return gone


def latest(dest_dir: Path) -> Path | None:
    mine = _ours(dest_dir)
    return mine[-1] if mine else None


def restore_check(path: Path) -> dict[str, int]:
    """The quarterly drill in one call: open the copy read-only, integrity_check, row counts of the
    tables that matter. Raises BackupError if anything is off."""
    if not path.is_file():
        raise BackupError("backup file not found")
    con = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        res = con.execute("PRAGMA integrity_check").fetchone()
        if not res or res[0] != "ok":
            raise BackupError("integrity_check failed")
        counts = {}
        for t in ("agents", "rooms", "messages", "tokens", "audit_log"):
            try:
                counts[t] = int(con.execute(f"SELECT count(*) FROM {t}").fetchone()[0])  # noqa: S608 (fixed names)
            except sqlite3.Error:
                counts[t] = -1
        return counts
    finally:
        con.close()
