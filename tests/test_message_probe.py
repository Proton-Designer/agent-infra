"""B3: a real message goes there and back between two test identities, and a miss is written down."""

from __future__ import annotations

import json

import pytest

from hub.agents.service import create_permanent
from hub.machines import incidents, message_probe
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


async def test_off_or_not_set_up_it_sends_nothing(probe, monkeypatch):
    h, make, written = probe
    count = "SELECT COUNT(*) AS n FROM messages"
    before = (await h.db.fetchone(count))["n"]
    assert await message_probe.once(h.db, h.app.state) is None  # neither identity
    await make("selftest")
    assert await message_probe.once(h.db, h.app.state) is None  # no stand-in
    await make("selftest-echo")
    monkeypatch.setattr(h.app.state.settings, "message_probe", "")
    assert await message_probe.once(h.db, h.app.state) is None
    assert (await h.db.fetchone(count))["n"] == before and written() == []


async def test_there_and_back_round_after_round_leaves_nothing_unread(probe):
    h, make, written = probe
    await make("selftest", "selftest-echo")
    for _ in range(3):
        assert await message_probe.once(h.db, h.app.state) == ""
    assert written() == []
    rows = await h.db.fetchall(
        "SELECT DISTINCT sender_id FROM messages WHERE body LIKE 'message probe %'"
    )
    assert {r["sender_id"] for r in rows} == {"selftest", "selftest-echo"}
    assert await h.db.fetchall("SELECT 1 FROM tasks") == []


async def test_a_message_that_is_not_there_is_written_down_and_three_are_a_card(probe, monkeypatch):
    h, make, written = probe
    await make("selftest", "selftest-echo")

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
