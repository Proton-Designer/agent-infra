"""SCRIPTS P1: hubkit against a real hub and a real brain-mcp on loopback, so its paths are the servers' own."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Literal

import pytest
import uvicorn

from hubkit import ApiError, Brain, Hub
from tests.brain.test_mcp_server import open_stack
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.conftest import make_team


@contextlib.asynccontextmanager
async def served(app, lifespan: Literal["on", "off"] = "on"):
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan=lifespan)
    )
    task = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


async def test_hubkit_does_a_members_round_of_work_over_http(hub):  # noqa: F811
    team = await make_team(hub)

    def work(url: str) -> None:
        lead, eng = Hub(url, team.tok["lead"]), Hub(url, team.tok["e1"])
        assert eng.me()["agent_id"] == "kg2-engineer-1" and eng.my_team() == "kg2"
        card = lead.add_task("kg2", "Wire it", "do it", assignee="kg2-engineer-1")
        waiting = eng.inbox()
        assert any(m["id"] == card["id"] for m in waiting)
        assert [m["id"] for m in eng.inbox()] == [m["id"] for m in waiting]  # reading marks nothing
        eng.mark_read(max(m["seq"] for m in waiting))
        assert eng.inbox() == []
        eng.move(card["id"], "in_progress")
        mine = eng.pipeline("kg2", assignee="kg2-engineer-1")["stages"]
        assert [c["id"] for c in mine["in_progress"]] == [card["id"]]
        eng.block(card["id"], "agent", "kg2-lead-1", "need a decision")
        eng.send("kg2-lead-1", "blocked, see the card")
        assert any(m["content"].startswith("blocked, see") for m in lead.inbox())
        with pytest.raises(ApiError) as said:
            eng.move("01NOPE", "complete")
        assert said.value.status == 404 and team.tok["e1"] not in str(said.value)

    async with served(hub.app, "off") as url:
        await asyncio.to_thread(work, url)


def test_a_token_never_travels_in_the_clear_and_none_is_an_error(monkeypatch):
    with pytest.raises(ApiError, match="in the clear"):
        Hub("http://example.com", "t")
    monkeypatch.delenv("HUB_TOKEN", raising=False)
    monkeypatch.delenv("HUB_TOKEN_FILE", raising=False)
    with pytest.raises(ApiError, match="no token"):
        Hub("http://127.0.0.1:1")
    with pytest.raises(ApiError, match="unreachable"):
        Hub("http://127.0.0.1:1", "t").me()


async def test_the_brain_is_called_as_plain_functions(tmp_path):
    async with open_stack(tmp_path) as st:
        token = await st.agent("reader", "local", ["brain:read:business"], ["brain:read:business"])

        def work(url: str) -> None:
            brain = Brain(url, token)
            got = brain.call("list_notes", {"folder": "Business/MHB"})
            assert "Acme" in str(got)
            with pytest.raises(ApiError):
                brain.call("no_such_tool")

        async with served(st.brain, "off") as url:
            await asyncio.to_thread(work, url)
