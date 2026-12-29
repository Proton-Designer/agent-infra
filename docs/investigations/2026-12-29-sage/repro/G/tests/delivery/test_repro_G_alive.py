"""Item 21: the hub answers its health checks while its loops are dead, its disk is full or its database is locked."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from pathlib import Path

import pytest

from hub.app import create_app
from hub.config import Settings
from tests.auth.conftest import Hub
from tests.delivery.conftest import hub  # noqa: F401

HUB = Path(__file__).resolve().parents[2] / "hub"


async def test_healthz_is_a_constant_and_only_the_heartbeats_peek_sees_a_locked_database(hub: Hub):
    token = await hub.make("heartbeat", scopes=["hub:read"])
    path = (await (await hub.db.conn.execute("PRAGMA database_list")).fetchone())[2]
    await hub.db.conn.execute("PRAGMA busy_timeout=200")
    peek = lambda: hub.client.get("/v1/inbox/peek", headers=hub.h(token))  # noqa: E731
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")  # another process holds the write lock
    try:
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            await peek()  # its token's last_used_at is a write (hub/auth/deps.py), at most once a minute
        assert (await hub.client.get("/healthz")).status_code == 200  # what `ops`, a deploy and any outside probe see
    finally:
        other.rollback()
        other.close()
    assert (await peek()).status_code == 200


async def test_dead_loops_still_healthy(tmp_path):
    """Every background task of the hub is ended, as after an error that leaves a loop. Nothing notices."""
    import httpx

    app = create_app(Settings(db_path=str(tmp_path / "hub.db")))
    before = asyncio.all_tasks()
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.2)
        loops = [t for t in asyncio.all_tasks() - before if "/hub/mcp/" not in repr(t) and "/hub/" in repr(t)]
        names = sorted(t.get_coro().__qualname__ for t in loops)
        print(len(names), names)
        assert len(loops) >= 5
        for t in loops:
            t.cancel()
        await asyncio.sleep(0.2)
        assert all(t.done() for t in loops)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            assert (await c.get("/healthz")).status_code == 200


def test_no_loop_is_watched():
    src = "\n".join(p.read_text() for p in HUB.rglob("*.py"))
    assert len(re.findall(r"asyncio\.create_task\(", src)) > 10
    assert src.count("add_done_callback") == 1  # hub/teams/provision.py, which only forgets the task
