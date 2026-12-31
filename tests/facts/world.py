"""A real migrated hub database with the test agents, two made-up ventures and a room everybody is in."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.auth.deps import AuthContext
from hub.db import migrate
from hub.db.conn import Database
from hub.db.util import new_id
from hub.facts import service
from hub.facts.rules import Category
from tests.hubtest import AGENTS

NOW = datetime(2026, 6, 15, 12, tzinfo=UTC)
ON = service.Config(mode="on")
TABLES = (
    "fact_subjects", "fact_aliases", "facts", "fact_history", "fact_years", "fact_questions",
    "fact_changes", "fact_forgotten", "fact_cards", "fact_card_sent",
)  # fmt: skip


def day(n: float) -> datetime:
    return NOW + timedelta(days=n)


def ctx(agent_id: str, *extra: str) -> AuthContext:
    a = next(a for a in AGENTS if a.id == agent_id)
    return AuthContext(a.id, a.kind, a.tier, a.lifecycle, None, a.scopes | set(extra), "t")


AYMAN, ALICE, BOB = ctx("ayman"), ctx("alice"), ctx("bob")


class World:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.bk = self.hc = ""

    async def say(self, sender: str, body: str, at: datetime = NOW, room: str = "room") -> str:
        mid = new_id()
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES (?,?,?,?,?)",
                (mid, room, sender, body, service.iso(at)),
            )
        return mid

    async def remember(
        self, who: AuthContext, subject: str = "Blue Kite", value: str = "ended", now: datetime = NOW,
        cfg: service.Config = ON, attribute: str = "status", **kw: Any,
    ) -> service.Outcome:  # fmt: skip
        req = service.Remember(subject, attribute, value, **kw)
        return await service.remember(self.db, who, req, now, cfg)

    async def his(self, body: str, at: datetime = NOW, value: str = "ended", **kw: Any) -> Any:
        """He writes it in the room and alice saves it with that message."""
        mid = await self.say("ayman", body, at)
        return await self.remember(ALICE, value=value, message_id=mid, **{"quote": body, **kw})

    async def speakers(self, *ids: str) -> None:
        await service.set_speakers(self.db, AYMAN, list(ids), NOW)

    async def rows(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in await self.db.fetchall(sql, params)]

    async def value(self, attribute: str = "status", subject: str | None = None) -> str | None:
        found = await self.rows(
            "SELECT value FROM facts WHERE state='current' AND attribute=? AND subject_id=?",
            attribute, subject or self.bk,
        )  # fmt: skip
        assert len(found) <= 1
        return found[0]["value"] if found else None

    async def past(self, why: str | None = None) -> list[tuple[str, str]]:
        found = await self.rows("SELECT value, why FROM fact_history ORDER BY said_at")
        return [(h["value"], h["why"]) for h in found if why in (None, h["why"])]

    async def dump(self) -> str:
        return json.dumps({t: await self.rows(f"SELECT * FROM {t} ORDER BY rowid") for t in TABLES})


@asynccontextmanager
async def world(tmp_path: Any) -> AsyncIterator[World]:
    db = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(db)
    await migrate.seed(db)
    at = service.iso(NOW)
    async with db.write() as c:
        for a in AGENTS:
            await c.execute(
                "INSERT INTO agents(id, kind, lifecycle, trust_tier, contact_policy, created_at) VALUES (?,?,?,?,?,?)",
                (a.id, a.kind, a.lifecycle, a.tier, a.contact_policy, at),
            )
        # its speakers are standing assistants: only those can be chosen (tests/trust/test_standing.py)
        await c.execute("UPDATE agents SET lifecycle='permanent' WHERE lifecycle='session'")
        for room in ("room", "private"):
            await c.execute(
                "INSERT INTO rooms(id, name, kind, created_by, created_at) VALUES (?,?,'channel','ayman',?)",
                (room, f"#{room}", at),
            )
        for a in AGENTS:
            for room in ("room", "private") if a.id in ("ayman", "bob") else ("room",):
                await c.execute(
                    "INSERT INTO members(room_id, agent_id, joined_at) VALUES (?,?,?)",
                    (room, a.id, at),
                )
    w = World(db)
    w.bk = (await service.add_subject(db, AYMAN, "Blue Kite", "venture", ["BK"], NOW))["id"]
    w.hc = (await service.add_subject(db, AYMAN, "Harbor Cafe", "venture", [], NOW))["id"]
    try:
        yield w
    finally:
        await db.close()


HOME = {"attribute": "home", "category": Category.HOME, "subject": "ayman"}
