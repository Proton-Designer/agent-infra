#!/usr/bin/env python3
"""TASK-162: one-off prod clean-up after the old Work board was retired. Idempotent; backs the database up FIRST.

Goals and directives are ONE table (`goals`; migration 017 added team_id, definition_of_done, archived_at ... to it), so:
  1. the four old build goals (Agent Hub v1, Control Center, Spectre over Slack, Remote access) become status 'done' = a COMPLETED
     directive (no row is deleted or rewritten otherwise; their linked tasks keep pointing at them);
  2. every directive of the archived team e2e-night that is not archived yet (the "E2E probe") gets archived_at set.
Each change writes an audit_log row. Run:  scripts/retire_old_goals.py [--db PATH] [--apply]   (default: dry run, prints what it would do)."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

OLD_GOALS = (
    "01M82QE1H7Q5BAAB4328J16SSM",  # Agent Hub v1 (phases 1-5 + Definition of done)
    "01M82QE1H9JFHA9909SXV0YX0J",  # Control Center (CC-1..CC-6)
    "01M82QE1HC824Z9HJST4DHTE5G",  # Spectre over Slack
    "01M82QE1HF207V9QXAZY8KXADA",  # Remote access from MacBook/phone
)
E2E_TEAM = "e2e-night"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
DEFAULT_DB = Path.home() / "Library/Application Support/agent-infra/hub/hub.db"


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def backup(db: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"hub-pre-task162-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.db"
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    out = sqlite3.connect(dest)
    try:
        src.backup(out)
    finally:
        out.close()
        src.close()
    dest.chmod(0o600)
    return dest


def retire(db: Path, *, apply: bool = False, backup_dir: Path | None = None) -> dict[str, object]:
    """Returns {'goals_completed': n, 'e2e_archived': n, 'backup': path|None}. Dry run changes nothing and makes no backup."""
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys=ON")
    con.execute(
        "PRAGMA busy_timeout=15000"
    )  # the hub is live (WAL): wait for its writers instead of failing
    marks = ",".join("?" * len(OLD_GOALS))
    goals = [
        r["id"]
        for r in con.execute(
            f"SELECT id FROM goals WHERE id IN ({marks}) AND team_id IS NULL AND status IN ('active','paused')",
            OLD_GOALS,
        )
    ]
    e2e = [
        r["id"]
        for r in con.execute(
            "SELECT id FROM goals WHERE team_id=? AND archived_at IS NULL", (E2E_TEAM,)
        )
    ]
    result: dict[str, object] = {
        "goals_completed": len(goals),
        "e2e_archived": len(e2e),
        "backup": None,
    }
    if not apply or not (goals or e2e):
        con.close()
        return result
    result["backup"] = str(backup(db, backup_dir or db.parent.parent / "backups" / "hub"))
    ts = _now()
    from hub.db.util import new_id

    with con:  # one transaction
        for gid in goals:
            con.execute("UPDATE goals SET status='done', updated_at=? WHERE id=?", (ts, gid))
            con.execute(
                "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
                (new_id(), ts, "ayman", "goal.retire", gid, '{"task":"TASK-162","to":"done"}'),
            )
        for gid in e2e:
            con.execute("UPDATE goals SET archived_at=?, updated_at=? WHERE id=?", (ts, ts, gid))
            con.execute(
                "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
                (
                    new_id(),
                    ts,
                    "ayman",
                    "directive.archive",
                    gid,
                    '{"task":"TASK-162","team":"e2e-night"}',
                ),
            )
    con.close()
    return result


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument(
        "--apply", action="store_true", help="really change the database (a backup is made first)"
    )
    a = ap.parse_args(argv)
    db = Path(a.db).expanduser()
    if not db.is_file():
        print(f"no database at {db}", file=sys.stderr)
        return 2
    r = retire(db, apply=a.apply)
    print(("APPLIED" if a.apply else "DRY RUN") + f": {r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
