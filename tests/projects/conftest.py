"""The real app (hub), Ayman, two agents and two domains; and what the sorter hands over, shaped like hub/sorter/ports.Sorted."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.domains import service as domains
from hub.projects import service as projects
from hub.sorter.ports import Sorted
from tests.delivery.conftest import hub  # noqa: F401

HIM = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")
AGENT = domains.Owner("agent", "atlas")
SAGE = domains.Owner("agent", "sage")
ME = domains.Owner("me", "ayman")


def sorted_as(**said: Any) -> Sorted:
    """What the sorter hands over."""
    usual = Sorted(
        verdict="task",
        domain_id=None,
        project_id=None,
        new_name="Renew the lease",
        summary="The landlord asks to renew",
        why="asks to renew",
        sure=True,
        categories=(),
        aliases=(("mail-1", "m1"),),
        sources=("mail-1",),
        guesses=(),
        at=datetime(2027, 1, 6, 15, tzinfo=UTC),
    )
    return replace(usual, **said)


@dataclass
class World:
    hub: Any
    atlas: str  # tokens
    sage: str
    work: str  # domain ids
    home: str

    @property
    def db(self) -> Any:
        return self.hub.db

    @property
    def state(self) -> Any:
        return self.hub.app.state

    async def land(self, **kw: Any) -> str | None:
        async with self.db.write() as c:
            out = await projects.land(self.db, c, sorted_as(**kw), datetime.now(UTC))
        return out.project_id

    async def create(self, name: str = "Taxes", **kw: Any) -> str:
        return await projects.create(self.db, self.state, HIM, name=name, **kw)

    async def get(self, pid: str) -> projects.Project:
        found = await projects.get(self.db, pid)
        assert found is not None
        return found

    async def inbox(self, token: str) -> list[dict[str, Any]]:
        r = await self.hub.client.get("/v1/inbox?limit=100", headers=self.hub.h(token))
        return r.json()["messages"]

    async def rows(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return [dict(r) for r in await self.db.fetchall(sql, args)]

    async def everything(self) -> dict[str, str]:
        """table -> all of its rows as one text."""
        names = await self.rows("SELECT name FROM sqlite_master WHERE type='table'")
        out = {}
        for n in (r["name"] for r in names):
            out[n] = str(await self.rows(f"SELECT * FROM {n}"))  # noqa: S608
        return out


@pytest.fixture
async def w(hub):  # noqa: F811
    atlas, sage = await hub.make("atlas"), await hub.make("sage")
    now = datetime.now(UTC)
    work = await domains.add_domain(hub.db, HIM, "Work", now)
    home = await domains.add_domain(hub.db, HIM, "Home", now)
    await domains.set_owners(hub.db, HIM, work, [AGENT], now)
    return World(hub, atlas, sage, work, home)
