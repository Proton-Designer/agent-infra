"""The board's small world (tests/items/conftest.py) with three agents, a list to ask them by, and turns that run on its clock."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

import pytest

from hub.auth.deps import AuthContext
from hub.items import store
from hub.owners.service import Owners, Route
from tests.items.conftest import (  # noqa: F401  (fixtures)
    QUIET_ID,
    FakePush,
    World,
    db,
    local,
    quiet_hours,
)

MIN = timedelta(minutes=1)
AGENTS = ("alpha", "bravo", "charlie")
WORD = "ZEBRAQUARTZ"  # stands in everything that comes from outside
OWNER = "ayman"


def ctx(agent_id: str, tier: str = "local", **more: Any) -> AuthContext:
    human = agent_id == OWNER
    return AuthContext(
        agent_id=agent_id,
        kind="human" if human else "claude_code",
        tier="owner" if human else tier,
        lifecycle="permanent",
        parent_id=None,
        scopes=frozenset({"hub:read", "hub:send"} | ({"admin"} if human else set())),
        token_id=f"t-{agent_id}",
        **more,
    )


@dataclass
class Desk:
    """The hub's side: the board, the sender, the owners, one clock."""

    w: World
    now: datetime
    owners: Owners = field(init=False)
    rung: list[tuple[str, int]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.restart()

    def restart(self) -> None:
        """All there is to remember is in the database."""
        self.owners = Owners(self.w.db, self.w.sender, notifier=self, mode="on")

    async def publish(self, room: str, seq: int, _to: list[str]) -> None:
        self.rung.append((room, seq))

    async def item(
        self,
        n: str = "g1",
        *,
        kind: str = "mail",
        severity: Literal["critical", "ordinary"] = "ordinary",
        area: str | None = None,
        needs: set[str] | None = None,
        assign: bool = True,
        aliases: tuple[store.Alias, ...] = (),
    ) -> str:
        """The hub reads a mail itself and gives it to somebody."""
        seen = store.Seen(
            kind=kind,
            aliases=aliases or (("gmail", n),),
            seen_at=self.now,
            severity=severity,
            title=f"Subject {WORD}",
            area=area,
            outside=True,
        )
        down = await self.owners.known_down(self.now)
        async with self.w.db.write() as c:
            result = await store.upsert(c, seen, self.now)
            await self.w.sender.plan(c, result, self.now)
            assert result.item_id
            posts = (
                await self.owners.assign(c, result.item_id, needs or set(), self.now, down)
                if assign
                else []
            )
        await self.owners.publish(posts)
        return result.item_id

    async def tick(self) -> None:
        self.w.push.advance(self.now)
        await self.owners.tick(self.now, await self.owners.known_down(self.now))
        async with self.w.db.write() as c:
            for name in ("calendar", "mail"):
                await store.collector_ok(c, name, self.now)
        await self.w.sender.tick(self.now)

    async def run(self, minutes: float) -> None:
        end = self.now + minutes * MIN
        while self.now < end:
            self.now += timedelta(seconds=30)
            await self.tick()

    async def turns(self, item_id: str | None = None) -> list[dict[str, Any]]:
        rows = await self.w.db.fetchall("SELECT * FROM item_turns ORDER BY given_at, turn")
        return [dict(r) for r in rows if item_id in (None, r["item_id"])]

    async def live(self, item_id: str) -> tuple[str, int]:
        """Who has it, and under which turn."""
        r = await self.w.db.fetchone(
            "SELECT agent_id, turn FROM item_turns WHERE item_id=? AND ended_at IS NULL", (item_id,)
        )
        assert r is not None
        return r["agent_id"], r["turn"]

    async def accept(self, item_id: str) -> tuple[AuthContext, int, str]:
        agent_id, turn = await self.live(item_id)
        got = await self.owners.accept(ctx(agent_id), item_id, turn, self.now)
        return ctx(agent_id), turn, got["token"]

    async def board(self, item_id: str) -> dict[str, Any]:
        r = await self.w.db.fetchone("SELECT * FROM items WHERE id=?", (item_id,))
        assert r is not None
        return dict(r)

    async def said_to(self, agent_id: str | None = None) -> list[str]:
        """Every message of the hub to agents, body and data."""
        rows = await self.w.db.fetchall(
            "SELECT room_id, body, data FROM messages WHERE sender_id='system' AND room_id LIKE 'dm:%' ORDER BY seq"
        )
        return [
            f"{r['body']} {r['data']}"
            for r in rows
            if OWNER not in r["room_id"].split(":")
            and (agent_id is None or agent_id in r["room_id"].split(":"))
        ]

    async def beat(self, agent_id: str) -> None:
        async with self.w.db.write() as c:
            await c.execute(
                "UPDATE presence SET heartbeat_at=? WHERE agent_id=?",
                (store.iso(self.now), agent_id),
            )

    def told(self) -> list[str]:
        """Without the first word about a critical mail itself (tests/items): here it is about who deals with it."""
        first = "Mail from someone on your critical list"
        return [text for _, text in self.w.told() if not text.startswith(first)]


async def add_agent(
    db_: Any, agent_id: str, kind: str = "claude_code", tier: str = "local"
) -> None:
    async with db_.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES (?,?,'permanent',?,?)",
            (agent_id, kind, tier, "2026-01-01T00:00:00.000Z"),
        )
        await c.execute("INSERT INTO presence(agent_id) VALUES (?)", (agent_id,))


@pytest.fixture
async def desk(db) -> AsyncIterator[Desk]:  # noqa: F811
    """10:00 on an ordinary day; alpha, bravo and charlie are asked in that order."""
    now = local(10)
    for a in AGENTS:
        await add_agent(db, a)
    w = World(db, FakePush(now), now)
    await w.watch()
    d = Desk(w, now)
    everything = frozenset({"mail", "calendar"})
    await d.owners.set_routes(ctx(OWNER), "*", [Route(a, everything) for a in AGENTS])
    yield d
