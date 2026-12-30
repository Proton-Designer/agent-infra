from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.auth.deps import AuthContext
from hub.db.conn import Database
from hub.db.migrate import migrate

HIM = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t")
NOW = datetime(2027, 1, 6, 16, tzinfo=UTC)
AT = "2027-01-01T00:00:00.000Z"


async def agent(db: Database, ident: str, **more: str | None) -> None:
    row = {"kind": "sdk_worker", "lifecycle": "permanent", "trust_tier": "local"} | more
    cols = ["id", "created_at", *row]
    async with db.write() as c:
        await c.execute(
            f"INSERT INTO agents({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",  # noqa: S608
            (ident, AT, *row.values()),
        )


async def team(db: Database, ident: str, lead: str | None, status: str = "running") -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO teams(id, name, host, status, lead_agent_id, created_at, updated_at) VALUES (?,?,'mini',?,?,?,?)",
            (ident, ident.title(), status, lead, AT, AT),
        )


async def count(db: Database, table: str, where: str = "1=1") -> int:
    row = await db.fetchone(f"SELECT COUNT(*) AS n FROM {table} WHERE {where}")  # noqa: S608
    assert row is not None
    return row["n"]


@pytest.fixture
async def db(tmp_path):
    out = await Database.open(str(tmp_path / "hub.db"))
    await migrate(out)
    await agent(out, "ayman", kind="human", trust_tier="owner")
    for name in ("atlas", "sage", "lead"):
        await agent(out, name)
    yield out
    await out.close()
