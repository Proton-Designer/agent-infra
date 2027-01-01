#!/usr/bin/env python3
"""Backup restore drill (TASK-060): prove the newest hub.db backup can actually be restored. READ-ONLY on production:
the backup is copied into a private temp dir and only the copy is opened for writing; the live hub.db is opened
`mode=ro` for comparison and never modified.

Checks (each a row, any FAIL = FAIL):
  newest     the newest `hub-<UTC>.db` in the backups dir, and its age (default < 36 h; backups run daily 03:15)
  integrity  PRAGMA integrity_check on the copy = ok
  live       PRAGMA quick_check on the live db (read-only) = ok; a damaged one names the backup to restore
  schema     the backup's migration level equals the live db's; an OLDER backup must bring the copy up to the live
             level with the hub's own migrator (clean apply), a NEWER one is a FAIL
  rows       agents / rooms / messages / tasks: backup <= live (rows only grow) and > 0 (tasks only if live has any)
Evidence: <evidence dir>/drill-backup-<UTC>.txt (first line RESULT: PASS|FAIL), read by scripts/dod-check.sh.
Usage: scripts/drill-backup.sh [--yes] [--dry-run] [--max-age-h N]   (--yes is accepted: nothing here needs it)
Env (tests): AGENT_INFRA_DATA, HUB_DB_PATH, DRILL_EVIDENCE_DIR."""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

PATTERN = re.compile(r"^hub-(\d{8}T\d{6}Z)\.db$")  # same as ops/backup.py
TABLES = ("agents", "rooms", "messages", "tasks")
MAX_AGE_H = 36.0

Row = tuple[str, str, str]  # (check, PASS|FAIL|SKIP, detail)


def data_dir() -> Path:
    return Path(
        os.environ.get("AGENT_INFRA_DATA", "~/Library/Application Support/agent-infra")
    ).expanduser()


def newest_backup(backups: Path) -> Path | None:
    try:
        mine = sorted((p for p in backups.iterdir() if PATTERN.match(p.name)), key=lambda p: p.name)
    except OSError:
        return None
    return mine[-1] if mine else None


def stamp_of(p: Path) -> datetime:
    m = PATTERN.match(p.name)
    assert m is not None
    return datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def level(con: sqlite3.Connection) -> int | None:
    try:
        r = con.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
    except sqlite3.Error:
        return None
    return int(r[0]) if r and r[0] is not None else None


def counts(con: sqlite3.Connection) -> dict[str, int]:
    out = {}
    for t in TABLES:
        try:
            out[t] = int(con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0])  # noqa: S608 (fixed names)
        except sqlite3.Error:
            out[t] = -1
    return out


def migrate_copy(copy: Path) -> list[int]:
    """Bring the COPY up to date with the hub's own migrator; raises on any error."""
    from hub.db.conn import Database
    from hub.db.migrate import migrate

    async def go() -> list[int]:
        db = await Database.open(str(copy))
        try:
            return await migrate(db)
        finally:
            await db.conn.close()

    return asyncio.run(go())


def drill(
    backups: Path, live_db: Path, now: datetime | None = None, max_age_h: float = MAX_AGE_H
) -> list[Row]:
    now = now or datetime.now(UTC)
    rows: list[Row] = []
    src = newest_backup(backups)
    if src is None:
        return [
            ("newest", "FAIL", f"no hub-<UTC>.db backup in {backups} (is the 03:15 job running?)")
        ]
    age_h = (now - stamp_of(src)).total_seconds() / 3600
    rows.append(
        ("newest", "PASS" if age_h < max_age_h else "FAIL",
         f"{src.name}, {age_h:.1f} h old (limit {max_age_h:g} h)")
    )  # fmt: skip
    tmp = Path(tempfile.mkdtemp(prefix="drill-backup."))
    tmp.chmod(0o700)
    try:
        copy = tmp / "restored.db"
        shutil.copyfile(src, copy)
        copy.chmod(0o600)
        con = sqlite3.connect(copy)
        try:
            try:
                res = con.execute("PRAGMA integrity_check").fetchone()
            except sqlite3.DatabaseError as e:  # not a database at all (truncated / overwritten)
                res = (str(e),)
            ok = bool(res) and res[0] == "ok"
            rows.append(
                (
                    "integrity",
                    "PASS" if ok else "FAIL",
                    "integrity_check = ok" if ok else f"integrity_check: {res[0] if res else '?'}",
                )
            )
            if not ok:
                return rows
            b_level, b_counts = level(con), counts(con)
        finally:
            con.close()
        try:
            live = sqlite3.connect(f"file:{live_db}?mode=ro", uri=True, timeout=5)
        except sqlite3.Error as e:
            rows.append(("schema", "FAIL", f"cannot open the live db read-only: {e}"))
            return rows
        try:
            rows.append(live_check(live, src.name))
            l_level, l_counts = level(live), counts(live)
        except sqlite3.Error as e:
            rows.append(("schema", "FAIL", f"cannot read the live db: {e}"))
            return rows
        finally:
            live.close()
        if b_level is None or l_level is None:
            rows.append(
                ("schema", "FAIL", f"no schema_migrations table (backup {b_level}, live {l_level})")
            )
        elif b_level == l_level:
            rows.append(("schema", "PASS", f"migration level {b_level} = live"))
        elif b_level > l_level:
            rows.append(
                (
                    "schema",
                    "FAIL",
                    f"the backup (level {b_level}) is NEWER than the live db ({l_level})",
                )
            )
        else:
            try:
                applied = migrate_copy(copy)
                con = sqlite3.connect(copy)
                try:
                    now_level = level(con)
                    ok = (con.execute("PRAGMA integrity_check").fetchone() or ("?",))[0] == "ok"
                finally:
                    con.close()
                good = now_level == l_level and ok
                rows.append(("schema", "PASS" if good else "FAIL",
                             f"backup level {b_level} < live {l_level}: migrations {applied} applied to the copy, now {now_level}"
                             + ("" if good else " (does not match live / integrity)")))  # fmt: skip
            except Exception as e:  # any migration failure = the backup could not be restored as is
                rows.append(
                    (
                        "schema",
                        "FAIL",
                        f"migrating the copy from level {b_level} to {l_level} failed: {type(e).__name__}",
                    )
                )
        for t in TABLES:
            b, lv = b_counts[t], l_counts[t]
            if b < 0 or lv < 0:
                rows.append((f"rows {t}", "FAIL", f"table missing (backup {b}, live {lv})"))
            elif b > lv:
                rows.append((f"rows {t}", "FAIL", f"backup has MORE rows than live ({b} > {lv})"))
            elif b == 0 and lv > 0:
                rows.append((f"rows {t}", "FAIL", f"backup has 0 rows, live has {lv}"))
            elif b == 0:
                rows.append(
                    (f"rows {t}", "SKIP", "0 in both (nothing to restore)")
                    if t == "tasks"
                    else (f"rows {t}", "FAIL", "0 rows")
                )
            else:
                rows.append((f"rows {t}", "PASS", f"backup {b} <= live {lv}"))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return rows


def live_check(live: sqlite3.Connection, restore_from: str) -> Row:
    """Damage that no row count touches shows only when SQLite reads the whole file."""
    try:
        found = (live.execute("PRAGMA quick_check(1)").fetchone() or ("no answer",))[0]
    except sqlite3.OperationalError as e:  # locked or unreachable says nothing about damage
        return ("live", "FAIL", f"the live db could not be checked: {e}")
    except sqlite3.DatabaseError as e:
        found = str(e)
    if found == "ok":
        return ("live", "PASS", "quick_check = ok")
    return (
        "live",
        "FAIL",
        f"the live db is damaged ({' '.join(found.split())[:120]}): restore {restore_from},"
        " docs/runbooks/production.md, Backups and restore",
    )


def render(rows: list[Row]) -> tuple[str, bool]:
    from drill_lib import render as _render

    return _render(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument(
        "--yes", action="store_true", help="accepted for symmetry with the other drills (read-only)"
    )
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--max-age-h", type=float, default=MAX_AGE_H)
    ap.add_argument("--backups", type=Path, default=None)
    ap.add_argument("--live-db", type=Path, default=None)
    a = ap.parse_args(argv)
    data = data_dir()
    backups = a.backups or data / "backups" / "hub"
    live = (
        a.live_db or Path(os.environ.get("HUB_DB_PATH", str(data / "hub" / "hub.db"))).expanduser()
    )
    if a.dry_run:
        print(f"drill-backup PLAN (read-only; nothing is changed): newest hub-<UTC>.db in {backups} -> copy to a temp dir -> "
              f"integrity_check, migration level vs {live} (older = migrate the COPY), row counts vs live, age < {a.max_age_h:g} h; "
              "evidence file drill-backup-<UTC>.txt")  # fmt: skip
        return 0
    rows = drill(backups, live, max_age_h=a.max_age_h)
    text, ok = render(rows)
    print(text)
    evdir = Path(os.environ.get("DRILL_EVIDENCE_DIR", str(data / "drills")))
    from drill_lib import write_evidence

    table = Path(tempfile.mkstemp(prefix="drill-backup-table.")[1])
    try:
        table.write_text(text + "\n", encoding="utf-8")
        if write_evidence(evdir, "drill-backup", 0 if ok else 1, table) != 0:
            print("drill-backup: WARNING could not write the evidence file", file=sys.stderr)
    finally:
        table.unlink(missing_ok=True)
    print(
        "drill-backup: " + ("PASS (the newest backup restores)" if ok else "FAIL (see the table)"),
        file=sys.stderr if not ok else sys.stdout,
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
