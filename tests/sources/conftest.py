"""The collectors with several accounts and Drive: the made-up Google of tests/collectors, one per stored sign-in, the real store
and sender, sorting switched on with a made-up Claude account. Never real Google."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest

from hub.auth.deps import AuthContext
from hub.collectors.config import Config
from hub.collectors.google import Which
from hub.collectors.loop import Collectors
from hub.items.sender import Config as SenderConfig
from hub.items.sender import Sender
from hub.sources import service
from hub.sources.registry import Accounts, Sources, keychain_item
from tests.collectors.conftest import FakeGoogle, World
from tests.items.conftest import TZ, FakePush, db, local, quiet_hours

__all__ = ["db", "quiet_hours"]  # fixtures

HIM = AuthContext("ayman", "human", "owner", "permanent", None, frozenset({"admin"}), "t")
AGENT = AuthContext("alpha", "sdk_worker", "local", "permanent", None, frozenset({"hub:send"}), "t")
FOLDER = "/claude/atlas"
BUSINESS = keychain_item("gmail", "business")
DRIVE = keychain_item("drive", "personal")
SEC, MIN = timedelta(seconds=1), timedelta(minutes=1)


@dataclass
class Town(World):
    """`google` is the personal account; the others by the name of their stored sign-in."""

    others: dict[str, FakeGoogle] = field(default_factory=dict)
    accounts: Accounts = None  # type: ignore[assignment]
    cfg: Config = None  # type: ignore[assignment]

    @property
    def business(self) -> FakeGoogle:
        return self.others[BUSINESS]

    @property
    def drive(self) -> FakeGoogle:
        return self.others[DRIVE]

    @property
    def sources(self) -> Sources:
        return Sources(self.accounts, self.cfg)

    async def turn(self) -> None:
        self.push.advance(self.now)
        for g in (self.google, *self.others.values()):
            g.now = self.now
        await self.collectors.turn(self.now)

    async def later(self, by: timedelta = MIN) -> None:
        self.now += by
        await self.turn()

    async def connect(self, *ids: str) -> None:
        for i in ids:
            assert await service.connect(self.db, HIM, i, self.accounts, self.now)

    async def disconnect(self, source_id: str) -> None:
        await service.disconnect(self.db, HIM, source_id, self.now)

    async def queue(self, source_id: str | None = None) -> list[Any]:
        rows = await self.db.fetchall(
            "SELECT * FROM sort_queue ORDER BY source_id, arrived_at, outside_id"
        )
        return [r for r in rows if source_id in (None, r["source_id"])]

    async def queued(self, source_id: str) -> list[str]:
        return [r["outside_id"] for r in await self.queue(source_id)]

    async def cursor(self, name: str) -> str | None:
        row = await self.db.fetchone("SELECT cursor FROM collectors WHERE name=?", (name,))
        return row["cursor"] if row else None


def make_town(db: Any, now: datetime, *, mode: str = "on", sorter: str = "on") -> Town:
    google, push = FakeGoogle(now), FakePush(now)
    others = {BUSINESS: FakeGoogle(now), DRIVE: FakeGoogle(now)}
    cfg = Config(
        gmail_mode=mode,
        calendar_mode=mode,
        tz=TZ,
        hub_mail="hub@example.test",
        sorter_mode=sorter,
        sorter_accounts=(FOLDER,),
        drive_own=("indexer@brain.iam.gserviceaccount.com",),
    )

    def other(_which: Which, item: str) -> FakeGoogle:
        return others[item]

    accounts = Accounts(lambda: google, other)
    sender = Sender(db, push, SenderConfig(mode="on", tz=TZ))
    collectors = Collectors(db, sender, lambda: google, cfg, accounts=accounts)
    return Town(db, google, push, collectors, now, others, accounts, cfg)


async def choose_account(w: World) -> None:
    await w.set("sorter_account", FOLDER)


@pytest.fixture
async def town(db) -> AsyncIterator[Town]:
    """10:00, the Mail and Calendar parts on, sorting on, nothing connected yet; one turn behind it."""
    w = make_town(db, local(10))
    await choose_account(w)
    await w.turn()
    w.now = local(10, 1)
    yield w


@pytest.fixture
async def connected(town: Town) -> Town:
    """Personal and Business Gmail, Calendar and Drive connected; the first pass of each is behind it."""
    await town.connect("gmail-personal", "gmail-business", "calendar", "drive")
    await town.turn()
    town.now += MIN
    return town
