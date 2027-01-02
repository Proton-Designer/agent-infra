"""B3: a real message goes to the hub's own receiver and back, and a miss is written down."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from hub import mcp as _first  # noqa: F401  hub.delivery.inbox cannot be imported first (a cycle on main)
from hub.agents import service as agents
from hub.agents.service import create_permanent
from hub.machines import incidents, message_probe
from ops import measure
from tests.delivery.conftest import hub  # noqa: F401


@pytest.fixture
def probe(hub, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "data"))
    monkeypatch.setattr(hub.app.state.settings, "message_probe", "on")

    async def make(*names: str) -> None:
        for name in names:
            await create_permanent(hub.db, None, id=name, kind="sdk_worker", tier="local", scopes=["hub:read", "hub:send"])  # fmt: skip

    def written() -> list[dict]:
        file = tmp_path / "data" / "run" / "incidents.jsonl"
        return [json.loads(x) for x in file.read_text().splitlines()] if file.exists() else []

    return hub, make, written


COUNT = "SELECT COUNT(*) AS n FROM messages"


async def test_off_or_without_the_selftest_identity_it_makes_and_sends_nothing(probe, monkeypatch):
    h, make, written = probe
    before = (await h.db.fetchone(COUNT))["n"]
    assert await message_probe.once(h.db, h.app.state) is None  # no self-test identity
    await make("selftest")
    monkeypatch.setattr(h.app.state.settings, "message_probe", "")
    assert await message_probe.once(h.db, h.app.state) is None
    assert (await h.db.fetchone(COUNT))["n"] == before and written() == []
    assert await h.db.fetchone("SELECT 1 FROM agents WHERE id='selftest-echo'") is None


async def test_there_and_back_with_a_receiver_nobody_can_sign_in_as_or_pick(probe):
    h, make, written = probe
    await make("selftest")
    for _ in range(3):
        assert await message_probe.once(h.db, h.app.state) == ""
    assert written() == []
    now = datetime.now(UTC)
    with sqlite3.connect(h.app.state.settings.db_path) as c:  # not in the day's delivery figures
        got = measure.delivery(c, now - timedelta(hours=1), now + timedelta(hours=1))
    assert got == {"n": 0, "half": None, "nine_of_ten": None, "unread": 0}
    rows = await h.db.fetchall(
        "SELECT DISTINCT sender_id FROM messages WHERE body LIKE 'message probe %'"
    )
    assert {r["sender_id"] for r in rows} == {"selftest", "selftest-echo"}
    assert await h.db.fetchall("SELECT 1 FROM tasks") == []
    assert await h.db.fetchall("SELECT 1 FROM tokens WHERE agent_id='selftest-echo'") == []
    assert "selftest-echo" not in [a["id"] for a in await agents.list_agents(h.db)]
    assert await agents.get_agent(h.db, "selftest-echo") is not None
    assert "selftest-echo" in agents.PROTECTED_IDS


async def test_an_agent_of_that_name_that_is_somebodys_is_left_alone(probe):
    h, make, written = probe
    await make("selftest", "selftest-echo")  # with a token: not the hub's
    before = (await h.db.fetchone(COUNT))["n"]
    assert await message_probe.once(h.db, h.app.state) is None
    assert (await h.db.fetchone(COUNT))["n"] == before


async def test_a_message_that_is_not_there_is_written_down_and_three_would_open_a_card(
    probe, monkeypatch
):
    h, make, written = probe
    await make("selftest")

    async def nothing(*a, **kw):
        return []

    monkeypatch.setattr(message_probe, "fetch_inbox", nothing)
    for _ in range(3):
        assert (
            await message_probe.once(h.db, h.app.state)
            == "sent to selftest-echo, not among its unread messages"
        )
    lines = written()
    assert len(lines) == 3 and all(
        x["key"] == "probe:message" and incidents.counted(x) for x in lines
    )
    now = incidents._at(lines[-1]["at"])
    assert now is not None
    (want,) = incidents.wanted(lines, [], {}, now)
    assert want.title == "Comes back: a test message does not arrive"
    assert "signing in and ringing are not part of it" in want.body
    monkeypatch.setattr(h.app.state.settings, "incident_cards", "on")  # still only "would open"
    await incidents.look(h.db, h.app.state, now)
    assert await incidents.would_open(h.db) == [want.title]
