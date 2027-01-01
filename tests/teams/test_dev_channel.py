"""HUB_TEAM_DEV_CHANNEL: the hub tells the host (with a run's spec and with each state report); silent when off."""

from __future__ import annotations

from tests.teams.conftest import make_team


async def test_the_hub_tells_the_host_only_when_the_setting_is_on(hub):
    t = await make_team(hub)
    run = (await t.call("owner", "GET", "/v1/teams/kg2/provision-runs")).json()["runs"][0]["id"]
    body = {"host": "mini", "members": [{"agent_id": "kg2-engineer-1", "state": "busy"}]}
    for on in (False, True):
        hub.app.state.settings.team_dev_channel = on
        spec = await t.call("owner", "GET", f"/v1/provision-runs/{run}/spec")
        told = await t.call("owner", "PUT", "/v1/teams/kg2/member-state", json=body)
        assert (spec.status_code, told.status_code) == (200, 200), (spec.text, told.text)
        assert spec.json().get("team_dev_channel") is (True if on else None)
        assert told.json().get("team_dev_channel") is (True if on else None)


async def test_the_hub_tells_the_host_his_names_for_the_accounts(hub):
    """SIGNIN-WARN: what the host says to him names the account as he does."""
    t = await make_team(hub)
    hub.app.state.settings.plan_accounts = ["main=@one", "claude-b=@two", "bare"]
    body = {"host": "mini", "members": []}
    told = await t.call("owner", "PUT", "/v1/teams/kg2/member-state", json=body)
    assert told.json()["account_names"] == {"main": "@one", "claude-b": "@two"}
