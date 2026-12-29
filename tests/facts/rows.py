"""Rows for the card, digest and nightly tests, written straight into a migrated database (made-up names)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from hub.db import migrate
from hub.db.conn import Database
from hub.db.util import new_id
from hub.facts.words import key

CHICAGO = ZoneInfo("America/Chicago")
TABLES = (
    "fact_subjects", "fact_aliases", "facts", "fact_history", "fact_years", "fact_questions", "fact_changes",
    "fact_forgotten", "fact_cards", "fact_card_sent",
)  # fmt: skip


def z(at: datetime | None) -> str | None:
    return (
        at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z") if at else None
    )


def at(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=UTC)  # type: ignore[arg-type]


def local(*parts: int) -> datetime:
    return datetime(*parts, tzinfo=CHICAGO).astimezone(UTC)  # type: ignore[arg-type]


@asynccontextmanager
async def migrated(path: Path) -> AsyncIterator[Database]:
    db = await Database.open(str(path / "hub.db"))
    await migrate.migrate(db)
    yield db
    await db.close()


async def insert(db: Database, table: str, **row: Any) -> str:
    row = {k: z(v) if isinstance(v, datetime) else v for k, v in row.items()}
    marks = ",".join("?" * len(row))
    async with db.write() as c:
        await c.execute(
            f"INSERT INTO {table}({','.join(row)}) VALUES ({marks})",
            tuple(row.values()),
        )
    return str(row.get("id", ""))


async def subject(db: Database, name: str, *nicks: str, kind: str = "venture") -> str:
    sid = await insert(
        db, "fact_subjects", id=new_id(), name=name, kind=kind, created_at=at(2025, 1, 1), created_by="test"
    )  # fmt: skip
    for label in (name, *nicks):
        await insert(
            db, "fact_aliases", norm=key(label), label=label, subject_id=sid, created_at=at(2025, 1, 1)
        )  # fmt: skip
    return sid


_WHAT = dict(
    category="venture", kind="declared", source="owner", said_by="ayman", quote="his words"
)


async def fact(db: Database, sid: str, value: str, said: datetime, **kw: Any) -> str:
    row = {**_WHAT, "attribute": "status", "state": "current", "created_at": said, **kw}
    return await insert(db, "facts", id=new_id(), subject_id=sid, value=value, said_at=said, **row)


async def past(db: Database, sid: str, value: str, ended: datetime, **kw: Any) -> str:
    row = {**_WHAT, "attribute": "status", "why": "replaced", "said_at": ended, **kw}
    return await insert(
        db, "fact_history", id=new_id(), subject_id=sid, value=value, ended_at=ended, created_at=ended, **row
    )  # fmt: skip


async def question(db: Database, topic: str, created: datetime, **kw: Any) -> str:
    return await insert(
        db, "fact_questions", id=new_id(), topic=topic, created_at=created, **{"why": "name", **kw}
    )


async def dump(db: Database) -> dict[str, list[tuple]]:
    return {
        t: [tuple(r) for r in await db.fetchall(f"SELECT * FROM {t} ORDER BY 1, 2")] for t in TABLES
    }


async def cell(db: Database, sql: str, *args: Any) -> Any:
    """The one value a query gives."""
    row = await db.fetchone(sql, args)
    assert row is not None
    return row[0]
