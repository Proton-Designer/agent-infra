import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
import uvicorn

from hub.agents import service
from hub.app import create_app
from hub.auth import scopes as sc
from hub.config import Settings
from hub.db.conn import Database
from hub.db.util import new_id, now
from tests.auth.conftest import Hub, hub  # noqa: F401  (re-export fixture)


async def add_message(
    h: Hub,
    sender: str,
    *,
    room: str = "room-general",
    body: str = "hi",
    kind: str = "text",
    mentions: list[str] | None = None,
    expires_at: str | None = None,
    publish_to: list[str] | None = None,
    task: bool = False,
) -> tuple[str, int]:
    """Insert a message via SQL (as eng2's send path would), then notify after commit."""
    mid = new_id()
    async with h.db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at,"
            " expires_at) VALUES (?,?,?,?,?,?,?,?)",
            (mid, room, sender, kind, body, json.dumps(mentions or []), now(), expires_at),
        )
        seq = cur.lastrowid
        if task:
            await c.execute("INSERT INTO tasks(message_id, updated_at) VALUES (?,?)", (mid, now()))
    assert seq is not None
    if publish_to is not None:
        await h.app.state.notifier.publish(room, seq, publish_to)
    return mid, seq


class Live:
    """A real uvicorn server on 127.0.0.1:<free port> (ASGITransport can't stream SSE or WS)."""

    def __init__(self, h: Hub, port: int) -> None:
        self.hub, self.port = h, port
        self.base = f"http://127.0.0.1:{port}"


@pytest.fixture
async def live(tmp_path) -> AsyncIterator[Live]:
    app = create_app(Settings(db_path=str(tmp_path / "live.db"), reaper_interval_s=0))
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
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
    h = Hub(httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}"), db, owner.token, app)
    try:
        yield Live(h, port)
    finally:
        await h.client.aclose()
        server.should_exit = True
        await asyncio.wait_for(task, 10)
