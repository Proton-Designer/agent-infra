# ruff: noqa: F811
"""TASK-232: presence from hook beacons. Own identity only, a state word only; stale claims lose their weight; a long permission
wait raises one card and the next beacon of any other kind clears it."""

from __future__ import annotations

import pytest

from hub.agents import service as agents
from hub.auth.tokens import in_seconds
from hub.console import home
from hub.delivery import hook_presence
from tests.delivery.conftest import hub  # noqa: F401


async def beacon(hub, token, state, **extra):
    return await hub.client.post(
        "/v1/agents/me/beacon", headers=hub.h(token), json={"state": state, **extra}
    )


async def age(hub, column: str, seconds: int):
    async with hub.db.write() as c:
        await c.execute(f"UPDATE agent_beacons SET {column}=?", (in_seconds(-seconds),))


async def of(hub, agent_id):
    got = await agents.get_agent(hub.db, agent_id)
    assert got
    return got["presence"]


async def cards(hub):
    return await hub.db.fetchall(
        "SELECT body FROM messages WHERE room_id='room-ops' AND json_extract(data,'$.alert')=?",
        (hook_presence.ALERT,),
    )


async def waits(hub) -> list[str]:
    got = await home._gather(hub.db, "ayman", home.datetime.now(home.UTC))
    texts = [x["summary"] for x in got["standalone"]]
    texts += [p["text"] for c in got["agents"] for p in c["parts"]]
    return [t for t in texts if "permission prompt" in t]


@pytest.fixture
def on(hub):
    hub.app.state.settings.hook_presence = True
    return hub


async def test_off_by_default_nothing_is_stored(hub):
    token = await hub.make("w1")
    r = await beacon(hub, token, "working")
    assert r.status_code == 200 and r.json() == {"enabled": False}
    assert await hub.db.fetchone("SELECT 1 FROM agent_beacons") is None


async def test_a_beacon_speaks_only_for_its_token_and_carries_no_content(on):
    token = await on.make("w1")
    await on.make("w2")
    assert (await on.client.post("/v1/agents/me/beacon", json={"state": "idle"})).status_code == 401
    for extra in ({"task": "secret"}, {"agent_id": "w2"}):
        assert (await beacon(on, token, "working", **extra)).status_code == 422
    assert (await beacon(on, token, "dancing")).status_code == 422
    assert (await beacon(on, token, "working")).status_code == 200
    rows = await on.db.fetchall("SELECT * FROM agent_beacons")
    assert [r["agent_id"] for r in rows] == ["w1"]
    assert set(rows[0].keys()) == {"agent_id", "state", "at", "since", "card_message_id"}


async def test_evidence_beats_the_declared_status_until_it_is_stale(on):
    token = await on.make("w1")
    await on.client.put("/v1/agents/me/status", headers=on.h(token), json={"status": "busy"})
    await beacon(on, token, "idle")
    got = await of(on, "w1")
    assert got["status"] == "idle" and got["evidence"]["stale"] is False
    await beacon(on, token, "working")
    assert (await of(on, "w1"))["status"] == "busy"
    await age(on, "at", hook_presence.STALE_S + 5)
    got = await of(on, "w1")
    assert (
        got["status"] == "idle" and got["evidence"]["stale"] is True
    )  # "busy" is no longer believed
    assert (await agents.list_agents(on.db, status="busy")) == []
    await beacon(on, token, "stopped")
    assert (await of(on, "w1"))["status"] == "offline"


async def test_a_long_permission_wait_raises_one_card_and_the_next_work_clears_it(on):
    token = await on.make("w1")
    await beacon(on, token, "blocked_permission")
    assert await hook_presence.raise_cards(on.db) == []  # not yet two minutes
    await age(on, "since", hook_presence.CARD_AFTER_S + 5)
    await beacon(on, token, "blocked_permission")  # a repeat does not restart the clock
    assert await hook_presence.raise_cards(on.db) == ["w1"]
    assert await hook_presence.raise_cards(on.db) == []
    [card] = await cards(on)
    assert card["body"].startswith("w1 waits on a permission prompt since ")
    assert len(await waits(on)) == 1
    await age(on, "at", hook_presence.STALE_S + 5)
    assert (await of(on, "w1"))["status"] == "blocked"  # a prompt is silent: no beacon is expected
    await beacon(on, token, "working")
    assert await waits(on) == [] and await hook_presence.open_cards(on.db) == set()
    assert (await of(on, "w1"))["status"] == "busy"


def test_the_agents_card_says_it() -> None:
    from hub.console.agents import flags_of

    base = {
        "expired": False,
        "token": True,
        "identity_lost": False,
        "team_status": "running",
        "wake": None,
        "wake_age_s": None,
    }
    wait = {"state": "blocked_permission", "since": "2026-11-26T08:31:00.000Z", "stale": False}
    [flag] = flags_of(**base, evidence=wait)
    assert flag["label"].startswith("waits on a permission prompt since ")
    stale = {"state": "working", "since": wait["since"], "stale": True}
    assert [f["label"] for f in flags_of(**base, evidence=stale)] == ["no recent signal"]
    assert flags_of(**base) == []
