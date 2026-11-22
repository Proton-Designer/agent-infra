from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from hub.agents import service
from hub.app import create_app
from hub.auth import scopes as sc
from hub.config import Settings
from hub.db.conn import Database


class Hub:
    def __init__(
        self, client: httpx.AsyncClient, db: Database, admin: str, app: Any = None
    ) -> None:
        self.client, self.db, self.admin, self.app = client, db, admin, app

    def h(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def make(self, id: str, tier: str = "local", scopes: list[str] | None = None) -> str:
        want = scopes if scopes is not None else sorted(sc.TIER_MAX_SCOPES[tier])
        c = await service.create_permanent(
            self.db, "test", id=id, kind="sdk_worker", tier=tier, scopes=want
        )
        return c.token


@pytest.fixture
async def hub(tmp_path: Path) -> AsyncIterator[Hub]:
    app = create_app(Settings(db_path=str(tmp_path / "hub.db"), reaper_interval_s=0))
    async with app.router.lifespan_context(app):
        db: Database = app.state.db
        owner = await service.create_permanent(
            db,
            None,
            id="ayman",
            kind="human",
            tier="owner",
            scopes=sorted(sc.ALL_SCOPES),
            allow_owner=True,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Hub(client, db, owner.token, app)
