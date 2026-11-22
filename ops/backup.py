"""hub.db backups: SQLite's online backup API (consistent with WAL, no stopping the hub), the copy
checked with integrity_check and written 0600, newest N kept."""

from __future__ import annotations

import os
import re
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path

PATTERN = re.compile(r"^hub-(\d{8}T\d{6}Z)\.db$")
KEEP = 14


class BackupError(Exception):
    pass


def backup_sqlite(src: Path, dest_dir: Path, *, now: datetime | None = None) -> Path:
    if not src.is_file():
        raise BackupError("source database not found")
    dest_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(dest_dir, 0o700)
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


def rotate(dest_dir: Path, keep: int = KEEP) -> list[Path]:
    """Delete all but the newest `keep` backups (never fewer than 1: the newest always survives);
    only files named like ours are ever touched. Stale `.partial` files from killed runs go too."""
    keep = max(1, keep)
    now = time.time()
    for p in dest_dir.glob(".hub-*.db.partial"):
        if now - p.stat().st_mtime > 86400:
            p.unlink(missing_ok=True)
    mine = sorted((p for p in dest_dir.iterdir() if PATTERN.match(p.name)), key=lambda p: p.name)
    gone = mine[:-keep]
    for p in gone:
        p.unlink()
    return gone


def latest(dest_dir: Path) -> Path | None:
    mine = sorted((p for p in dest_dir.iterdir() if PATTERN.match(p.name)), key=lambda p: p.name)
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
