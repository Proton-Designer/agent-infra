"""brain-mcp /healthz answers in time whatever Neo4j does, and says that Neo4j is the cause: silence would have the watchdog
restart a brain-mcp that is fine."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from brain.mcp import app as brain_app
from tests.brain.mcp_fakes import FakeReader, FakeSource


class Graph(FakeReader):
    def __init__(self, ping) -> None:
        super().__init__([])
        self.how, self.asked = ping, 0

    async def ping(self) -> bool:
        self.asked += 1
        return await self.how()


async def health(reader: Graph, times: int = 1) -> list[tuple[int, dict, float]]:
    app = brain_app.create_app(reader, FakeSource({}), None)  # type: ignore[arg-type]  # /healthz asks nobody who you are
    got = []
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8710"
    ) as c:
        for _ in range(times):
            t0 = time.monotonic()
            r = await c.get("/healthz")
            got.append((r.status_code, r.json(), time.monotonic() - t0))
    return got


async def well() -> bool:
    return True


async def gone() -> bool:
    return False


async def test_a_graph_that_answers_is_ok_and_one_that_says_no_names_neo4j():
    assert [x[:2] for x in await health(Graph(well))] == [(200, {"status": "ok"})]
    assert [x[:2] for x in await health(Graph(gone))] == [
        (503, {"status": "graph_unavailable", "cause": "neo4j"})
    ]


async def test_a_graph_that_hangs_is_answered_for_and_is_not_asked_twice_at_once(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(brain_app, "PING_S", 0.2)
    let_go = asyncio.Event()

    async def stuck() -> bool:
        try:
            await let_go.wait()
        except asyncio.CancelledError:
            await let_go.wait()  # a driver that does not let go when asked to stop
        return True

    reader = Graph(stuck)
    got = await health(reader, 3)
    assert [x[:2] for x in got] == [(503, {"status": "graph_unavailable", "cause": "neo4j"})] * 3
    assert all(took < 2 for *_, took in got) and reader.asked == 1
    let_go.set()
    await asyncio.sleep(0.05)


async def test_the_real_limit_is_within_what_the_watchdog_and_the_heartbeat_wait():
    assert brain_app.PING_S < 5
