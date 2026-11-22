"""Shared test harness: in-process hub app with a migrated temp DB and a header-driven override
of the real `current_agent` dependency (X-Test-Agent: <agent id>). Token paths: tests/auth."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

import httpx
from fastapi import FastAPI, Request

from hub.auth.deps import AuthContext, current_agent
from hub.db import migrate
from hub.db.conn import Database
from hub.db.util import now
from hub.limits.api import router as limits_router
from hub.messages.api import router as messages_router
from hub.rooms.api import router as rooms_router

ALL = frozenset({"hub:read", "hub:send", "hub:rooms", "hub:tasks"})


@dataclass
class A:
    id: str
    kind: str
    tier: str
    scopes: frozenset[str] = ALL
    lifecycle: str = "session"
    contact_policy: str = "open"


AGENTS = [
    A("ayman", "human", "owner", ALL | {"admin"}, "permanent"),
    A("alice", "claude_code", "local"),
    A("bob", "claude_code", "local"),
    A("carol", "sdk_worker", "local"),
    A("pub", "chatgpt", "public"),
    A("spectre", "spectre", "external", ALL, "permanent", "contacts_only"),
    A("shy", "sdk_worker", "local", ALL, "session", "block_all"),
    A("ro", "claude_code", "local", frozenset({"hub:read"})),
    A("dave", "sdk_worker", "local"),
]


@asynccontextmanager
async def hub(tmp_path) -> AsyncIterator[tuple[httpx.AsyncClient, Database]]:
    db = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(db)
    await migrate.seed(db)
    ts = now()
    async with db.write() as c:
        for a in AGENTS:
            await c.execute(
                "INSERT INTO agents(id, kind, lifecycle, trust_tier, scopes, contact_policy, "
                "created_at) VALUES (?,?,?,?,'[]',?,?)",
                (a.id, a.kind, a.lifecycle, a.tier, a.contact_policy, ts),
            )
    from hub.rooms.service import join_system_rooms

    for a in AGENTS:
        await join_system_rooms(db, a.id)
    by_id = {a.id: a for a in AGENTS}

    app = FastAPI()
    app.state.db = db

    async def fake_auth(request: Request) -> AuthContext:
        a = by_id[request.headers["x-test-agent"]]
        return AuthContext(
            agent_id=a.id,
            kind=a.kind,
            tier=a.tier,
            lifecycle=a.lifecycle,
            parent_id=None,
            scopes=a.scopes,
            token_id="t-" + a.id,
        )

    app.dependency_overrides[current_agent] = fake_auth
    app.include_router(rooms_router, prefix="/v1")
    app.include_router(messages_router, prefix="/v1")
    app.include_router(limits_router, prefix="/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:
        yield client, db
    await db.close()


def as_(agent: str) -> dict[str, str]:
    return {"x-test-agent": agent}
