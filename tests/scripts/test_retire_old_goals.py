"""TASK-162: scripts/retire_old_goals.py: old build goals -> completed directives, e2e-night directives archived; idempotent, backup first."""

from __future__ import annotations

import asyncio
import importlib.util
import sqlite3
from pathlib import Path

from hub.db import migrate
from hub.db.conn import Database

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location(
    "retire_old_goals", ROOT / "scripts" / "retire_old_goals.py"
)
mod = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
spec.loader.exec_module(mod)  # type: ignore[union-attr]


async def make_db(tmp_path) -> Path:
    path = tmp_path / "hub" / "hub.db"
    path.parent.mkdir()
    db = await Database.open(str(path))
    await migrate.migrate(db)
    await migrate.seed(db)
    async with db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('e2e-night','E2E Night','mini','archived','2026-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z')"
        )
        for gid in (*mod.OLD_GOALS, "OTHERGOAL000000000000000000"):
            await c.execute(
                "INSERT INTO goals(id,title,status,created_at,updated_at) VALUES (?,?, 'active','2026-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z')",
                (gid, f"goal {gid[-4:]}"),
            )
        await c.execute(
            "INSERT INTO goals(id,title,status,team_id,created_at,updated_at) VALUES ('PROBE','E2E probe','active','e2e-night','2026-01-01T00:00:00.000Z','2026-01-01T00:00:00.000Z')"
        )
    await db.close()
    return path


def rows(path: Path) -> dict[str, tuple]:
    con = sqlite3.connect(path)
    try:
        return {r[0]: r[1:] for r in con.execute("SELECT id, status, archived_at FROM goals")}
    finally:
        con.close()


def test_dry_run_changes_nothing_and_makes_no_backup(tmp_path):
    path = asyncio.run(make_db(tmp_path))
    r = mod.retire(path)
    assert r == {"goals_completed": 4, "e2e_archived": 1, "backup": None}
    assert all(v == ("active", None) for v in rows(path).values())
    assert not (tmp_path / "backups").exists()


def test_apply_backs_up_first_completes_the_four_archives_the_probe_and_is_idempotent(
    tmp_path,
):
    path = asyncio.run(make_db(tmp_path))
    r = mod.retire(path, apply=True)
    assert (r["goals_completed"], r["e2e_archived"]) == (4, 1)
    bk = Path(str(r["backup"]))
    assert (
        bk.is_file()
        and bk.parent == tmp_path / "backups" / "hub"
        and (bk.stat().st_mode & 0o777) == 0o600
    )
    assert rows(bk)["PROBE"] == ("active", None)  # the backup is the state BEFORE the change
    after = rows(path)
    for gid in mod.OLD_GOALS:
        assert (
            after[gid][0] == "done" and after[gid][1] is None
        )  # a completed directive, not archived, not deleted
    assert after["OTHERGOAL000000000000000000"] == ("active", None)  # anything else is untouched
    assert after["PROBE"][0] == "active" and after["PROBE"][1] is not None
    con = sqlite3.connect(path)
    assert (
        con.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action IN ('goal.retire','directive.archive')"
        ).fetchone()[0]
        == 5
    )
    con.close()
    again = mod.retire(path, apply=True)  # second run: nothing to do, no second backup
    assert again == {"goals_completed": 0, "e2e_archived": 0, "backup": None}
    assert len(list((tmp_path / "backups" / "hub").iterdir())) == 1
