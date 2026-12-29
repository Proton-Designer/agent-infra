"""REST /v1/facts: off by default, who may call what, and one round trip."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import httpx
import pytest
from fastapi import FastAPI, Request

from hub.auth.deps import current_agent
from hub.facts import card, service, watch
from hub.facts.api import router
from hub.trust import service as trust
from tests.facts.world import ON, ctx


@pytest.fixture
async def api(w):
    app = FastAPI()
    app.state.db, app.state.facts = w.db, ON

    async def who(request: Request):
        return ctx(*request.headers["x-test-agent"].split("+"))

    app.dependency_overrides[current_agent] = who
    app.include_router(router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:

        async def call(agent: str, method: str, path: str = "", **json):
            return await client.request(method, "/v1/facts" + path, headers={"x-test-agent": agent}, json=json or None)  # fmt: skip

        call.app = app  # type: ignore[attr-defined]
        yield call


KITE = {"subject": "Blue Kite", "attribute": "status", "value": "ended"}
CALLS = [
    ("POST", "", KITE), ("GET", "", {}), ("GET", "/subject/bk", {}), ("GET", "/questions", {}),
    ("POST", "/questions/x/answer", {"answer": "yes"}), ("POST", "/undo/x", {}),
    ("POST", "/forget", {"phrase": "Blue Kite"}), ("PUT", "/speakers", {"ids": []}),
    ("POST", "/subjects", {"name": "Red Lantern", "kind": "venture"}),
]  # fmt: skip


async def test_everything_is_404_while_off(api):
    api.app.state.facts = None
    for method, path, body in CALLS:
        assert (await api("ayman", method, path, **body)).status_code == 404, path


async def test_who_may_call_what(api):
    codes = {
        agent: [(await api(agent, m, p, **b)).status_code for m, p, b in CALLS]
        for agent in ("pub", "spectre", "ro", "alice", "ayman")
    }
    assert codes == {
        "pub": [200, 200, 403, 403, 403, 403, 403, 403, 403],
        "spectre": [200, 200, 403, 403, 403, 403, 403, 403, 403],
        "ro": [403, 200, 200, 403, 403, 403, 403, 403, 403],
        "alice": [200, 200, 200, 403, 403, 403, 403, 403, 403],
        "ayman": [200, 200, 200, 200, 404, 404, 200, 200, 201],
    }


async def test_a_tier_that_cannot_read_learns_nothing_by_writing(api, w):
    await api("ayman", "POST", "", **KITE)
    mid = await w.say("ayman", "Blue Kite is over")
    told = {
        (await api("pub", "POST", "", **{**KITE, **kw})).text
        for kw in (
            {},
            {"value": "live"},
            {"subject": "Red Lantern"},
            {"message_id": mid, "quote": "Blue Kite is over"},
        )
    }
    assert len(told) == 1 and "noted" in told.pop()


async def test_a_round_trip(api, w):
    r = await api("alice", "POST", "", **KITE, origin="his_words", quote="Blue Kite is over")
    assert r.json()["result"] == "asked"
    (q,) = (await api("ayman", "GET", "/questions")).json()["questions"]
    assert (q["why"], q["subject"], q["value"], q["said_by"]) == ("speaker", "Blue Kite", "ended", "alice")  # fmt: skip
    r = await api("ayman", "POST", f"/questions/{q['id']}/answer", answer="yes")
    assert r.json()["result"] == "saved"
    (f,) = (await api("alice", "GET")).json()["facts"]
    assert (f["subject"], f["value"], f["source"]) == ("Blue Kite", "ended", "owner")
    assert "ended" in (await api("alice", "GET", "/subject/BK")).json()["text"]
    near = await api("alice", "GET", "/subject/Blue Kyte")
    assert near.status_code == 404 and near.json()["detail"]["near"] == ["Blue Kite"]
    (change,) = await w.rows("SELECT id FROM fact_changes")
    assert (await api("ayman", "POST", f"/undo/{change['id']}")).json()["restored"] is False
    assert (await api("alice", "GET")).json() == {"facts": []}


async def test_a_read_leaves_out_what_has_ended_and_writes_nothing_the_sweep_does_not_in_shadow(
    api, w
):
    past = {"valid_to": "2020-01-01T00:00:00Z"}
    await api("ayman", "POST", "", **KITE)
    async with w.db.write() as c:
        await c.execute("UPDATE facts SET valid_to=?", (past["valid_to"],))
    before = await w.dump()
    shadow = service.Config(mode="shadow")
    for mode in (shadow, ON):
        api.app.state.facts = mode
        assert (await api("alice", "GET")).json() == {"facts": []}
        assert "Nothing current" in (await api("alice", "GET", "/subject/Blue Kite")).json()["text"]
        assert await w.dump() == before
    await watch.sweep(w.db, datetime.now(UTC), shadow)
    assert await w.past() == []
    await watch.sweep(w.db, datetime.now(UTC), ON)
    assert await w.past() == [("ended", "ended")]


async def test_a_date_needs_its_zone(api):
    r = await api("ayman", "POST", "", **KITE, valid_to="2030-01-01T00:00:00")
    assert r.status_code == 422


async def test_a_low_trust_reader_gets_exactly_what_the_card_shows(api, w):
    await api("ayman", "POST", "", **KITE)
    await api("ayman", "POST", "", subject="ayman", attribute="home", value="Springfield", category="home")  # fmt: skip
    for attribute, category in (("salary", "money"), ("visa", "identity"), ("mood", "other")):
        await api("ayman", "POST", "", subject="ayman", attribute=attribute, value="marker", category=category)  # fmt: skip
    await api("alice", "POST", "", subject="Harbor Cafe", attribute="status", value="live")
    assert len((await api("alice", "GET")).json()["facts"]) == 5
    shown = await card.card_facts(w.db, datetime.now(UTC))
    want = json.loads(json.dumps([card.as_json(f) for f in shown]))
    assert [f["value"] for f in want] == ["Springfield", "ended"]
    for low in ("pub", "spectre"):
        assert (await api(low, "GET")).json() == {"facts": want}


async def test_the_speakers_are_named_by_him_alone(api, w):
    assert (await api("ayman", "PUT", "/speakers", ids=["alice"])).json() == {"speakers": ["alice"]}
    assert await trust.speakers(w.db) == ["alice"]
    assert (await api("ayman", "PUT", "/speakers", ids=["spectre"])).status_code == 422
    # "ayman" holds the admin scope here; an agent that holds it too is still not him
    assert (await api("alice+admin", "PUT", "/speakers", ids=["alice"])).status_code == 403
