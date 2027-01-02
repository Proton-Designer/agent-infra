"""BRAIN-BLIND: the host's word that a member cannot read the Brain is on the System panel, and goes when it can."""

from __future__ import annotations

from hub.console import home
from tests.teams.conftest import make_team


async def test_blind_is_said_and_cleared(hub):  # noqa: F811
    t = await make_team(hub)

    async def say(brain: str) -> list[str]:
        body = {"members": [{"agent_id": "kg2-lead-1", "state": "idle", "brain": brain}]}
        assert (
            await t.call("director", "PUT", "/v1/teams/kg2/member-state", json=body)
        ).status_code == 200
        panel = await home.system_panel(hub.db, hub.app.state, [])
        return [p["text"] for p in panel["problems"] if p["key"] == "brain-blind"]

    assert await say("missing") == [
        "kg2-lead-1 cannot search or read the notes (its session has no Brain server)"
    ]
    assert "does not answer" in (await say("silent"))[0]
    assert await say("ok") == []
