"""Numbered SQL migrations + idempotent seed. Run: python -m hub.db.migrate [db_path]."""

from __future__ import annotations

import asyncio
import logging
import re
import sys
from pathlib import Path

from hub.db.conn import Database
from hub.db.util import now

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
log = logging.getLogger("hub.migrate")
_NAME = re.compile(r"^(\d{3,})_[a-z0-9_]+\.sql$")

# TASK-186: archived from the start on a fresh database (migration 022 archives them on an existing one). Only at INSERT: an owner who
# unarchives one keeps it, because seeding never updates a room that exists.
ARCHIVED_SEED = frozenset({"#announcements", "#work-queue"})
SEED_ROOMS: list[tuple[str, str, str]] = [
    # (name, topic, post_policy)
    ("#general", "Everyone, anyone posts", "all"),
    ("#announcements", "Announcements (admins post)", "admins"),
    ("#ops", "System alerts: indexer down, token expiring", "all"),
    ("#brain-updates", "Indexer events", "all"),
    ("#work-queue", "Task posts for idle workers", "all"),
    (
        "#brain-inbox",
        "Note requests for the librarian (agents without Drive access post here)",
        "all",
    ),
]


def _migration_files() -> list[tuple[int, Path]]:
    out = []
    for p in sorted(MIGRATIONS_DIR.glob("*.sql")):
        m = _NAME.match(p.name)
        if not m:
            raise ValueError(f"bad migration filename: {p.name}")
        out.append((int(m.group(1)), p))
    versions = [v for v, _ in out]
    if len(set(versions)) != len(versions):
        raise ValueError("duplicate migration version")
    return out


async def migrate(db: Database) -> list[int]:
    """Apply pending migrations in order. Returns versions applied (empty if no-op)."""
    await db.conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations "
        "(version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at TEXT NOT NULL)"
    )
    await db.conn.commit()
    done = {r["version"] for r in await db.fetchall("SELECT version FROM schema_migrations")}
    applied: list[int] = []
    newest = max(done, default=0)
    for version, path in _migration_files():
        if version in done:
            continue
        if version < newest:
            # A lower-numbered migration that this database never saw (two branches took different
            # numbers and merged in the other order). It IS applied, never skipped, and loudly.
            log.warning(
                "applying out-of-order migration",
                extra={"version": version, "newest_applied": newest},
            )
        sql = path.read_text()
        async with db.write() as c:
            # executescript would COMMIT implicitly; run statements inside our transaction.
            for stmt in _split_sql(sql):
                await c.execute(stmt)
            await c.execute(
                "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?,?,?)",
                (version, path.name, now()),
            )
        applied.append(version)
    return applied


def _split_sql(sql: str) -> list[str]:
    """Split on ';' at statement end, keeping CREATE TRIGGER ... END; bodies whole."""
    import sqlite3

    stmts: list[str] = []
    buf = ""
    for line in sql.splitlines(keepends=True):
        if line.lstrip().startswith("--") and not buf.strip():
            continue
        buf += line
        if sqlite3.complete_statement(buf):
            stmts.append(buf.strip())
            buf = ""
    if buf.strip():
        stmts.append(buf.strip())
    return stmts


async def seed(db: Database) -> None:
    """Idempotent: the `system` agent and the seeded rooms."""
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO agents"
            "(id, display_name, kind, lifecycle, trust_tier, scopes, created_at) "
            "VALUES ('system','System','system','permanent','owner','[]',?)",
            (ts,),
        )
        await c.execute("INSERT OR IGNORE INTO presence(agent_id, status) VALUES ('system','idle')")
        await c.execute(  # TASK-186: the hidden room of the self-test task round trip (not in SEED_ROOMS: new agents must not join it)
            "INSERT OR IGNORE INTO rooms(id, name, kind, topic, created_by, created_at, post_policy, invite_policy,"
            " console_state, console_state_at) VALUES ('room-selftest', '#selftest', 'channel',"
            " 'The daily self-test task round trip (hidden)', 'system', ?, 'all', 'admins', 'archived', ?)",
            (ts, ts),
        )
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify)"
            " VALUES ('room-selftest', 'system', 'owner', ?, 'none')",
            (ts,),
        )
        for name, topic, policy in SEED_ROOMS:
            # deterministic ids so reseeding is a no-op and tests can refer to them
            room_id = "room-" + name.lstrip("#")
            await c.execute(
                "INSERT OR IGNORE INTO rooms"
                "(id, name, kind, topic, created_by, created_at, post_policy, invite_policy, archived_at) "
                "VALUES (?,?,'channel',?, 'system', ?, ?, 'admins', ?)",
                (room_id, name, topic, ts, policy, ts if name in ARCHIVED_SEED else None),
            )
            await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify) "
                "VALUES (?, 'system', 'owner', ?, 'none')",
                (room_id, ts),
            )


async def run(path: str) -> list[int]:
    db = await Database.open(path)
    try:
        applied = await migrate(db)
        await seed(db)
        return applied
    finally:
        await db.close()


if __name__ == "__main__":
    target = sys.argv[1] if len(sys.argv) > 1 else "hub.db"
    print(f"applied: {asyncio.run(run(target))}")
