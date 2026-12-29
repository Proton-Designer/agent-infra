"""REST: 404 while off, one round trip, and who may call what."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI, Request

from hub.auth.deps import current_agent
from hub.owners.api import router
from tests.owners.conftest import OWNER, WORD, ctx


@pytest.fixture
async def api(desk):
    app = FastAPI()
    app.state.db, app.state.owners = desk.w.db, desk.owners

    async def who(request: Request):
        return ctx(request.headers["x-test-agent"])

    app.dependency_overrides[current_agent] = who
    app.include_router(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as client:

        async def call(agent: str, method: str, path: str, **body):
            return await client.request(
                method, f"/v1/items{path}", headers={"x-test-agent": agent}, json=body or None
            )

        yield call


async def test_404_while_off(desk, api):
    desk.owners.default_mode = "off"
    for method, path in (
        ("GET", "/mine"),
        ("POST", "/report"),
        ("GET", "/routes"),
        ("PUT", "/routes/x"),
        ("POST", "/i1/accept"),
        ("POST", "/i1/claim"),
        ("POST", "/i1/finish"),
        ("POST", "/i1/refuse"),
        ("POST", "/i1/second-opinion"),
    ):
        assert (await api("alpha", method, path)).status_code == 404, path


async def test_a_turn_over_rest(desk, api, monkeypatch):
    monkeypatch.setattr("hub.owners.api._now", lambda: desk.now)
    item = await desk.item()
    mine = (await api("alpha", "GET", "/mine")).json()["items"]
    assert [m["item_id"] for m in mine] == [item] and WORD in mine[0]["outside"]["title"]
    got = (await api("alpha", "POST", f"/{item}/accept", turn=1)).json()
    held = {"turn": 1, "token": got["token"]}
    mail = {"act": "send_mail", "target": "pat@client.test"}
    assert (await api("alpha", "POST", f"/{item}/claim", **held, **mail)).json()["granted"]
    r = await api("alpha", "POST", f"/{item}/claim", **held, **mail)
    assert r.status_code == 409 and r.json()["detail"]["code"] == "claimed"
    r = await api("alpha", "POST", f"/{item}/finish", **held, outcome="Answered")
    assert r.json() == {"item_id": item, "closed": True}
    r = await api("alpha", "POST", f"/{item}/refuse", **held)
    assert r.status_code == 409


async def test_reports_cannot_be_urgent(desk, api):
    r = await api(
        "alpha", "POST", "/report", ids=[["gmail", "g9"]], kind="mail", severity="critical"
    )
    item = await desk.board(r.json()["item_id"])
    assert (item["severity"], item["outside"], item["state"]) == ("ordinary", 1, "assigned")


async def test_the_list_and_second_opinions_are_his(desk, api):
    body = {"routes": [{"agent_id": "bravo", "can": ["mail"]}]}
    assert (await api("alpha", "PUT", "/routes/calls", **body)).status_code == 403
    assert (await api("alpha", "GET", "/routes")).status_code == 403
    r = await api(OWNER, "PUT", "/routes/calls", **body)
    assert r.json()["routes"]["calls"] == body["routes"]
    assert (await api("alpha", "POST", "/i1/second-opinion")).status_code == 403
    assert (await api(OWNER, "POST", "/i1/second-opinion")).status_code == 409
