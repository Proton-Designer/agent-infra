# ruff: noqa: F811
"""TEAMS-ANY-MACHINE (steps 1-3): a machine is offered once its team-supervisor has reported; a team on a machine whose supervisor has
gone quiet shows Down (its members offline) and is not touched until it is back; each supervisor reaches only its own machine."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.machines import service as machines
from hub.teams import status as tstatus
from tests.console.test_console import HX, login
from tests.teams.conftest import Team, hub, make_team, spec  # noqa: F401

pytestmark = pytest.mark.asyncio
PROV = ["hub:read", "hub:send", "hub:teams", "hub:directives", "hub:provision"]


def iso(ago_s: float = 0) -> str:
    t = datetime.now(UTC) - timedelta(seconds=ago_s)
    return t.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def report(hub, host: str, ago_s: float = 0) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,'{}')"
            " ON CONFLICT(host) DO UPDATE SET last_report_at=excluded.last_report_at",
            (host, iso(ago_s)),
        )


async def supervisor(hub, agent_id: str, machine: str) -> dict[str, str]:
    tok = await hub.make(agent_id, scopes=PROV)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine=? WHERE id=?", (machine, agent_id))
    return hub.h(tok)


async def macbook_team(hub) -> Team:
    await report(hub, "macbook")
    t = await make_team(hub, host="macbook")
    async with hub.db.write() as c:  # provisioned and running there
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    return t


async def test_a_machine_is_down_only_after_it_reported_and_went_quiet(hub):
    assert (await machines.host_state(hub.db, "macbook"))[
        "known"
    ] is False  # never reported: not "down"
    await report(hub, "macbook")
    assert {k: (await machines.host_state(hub.db, "macbook"))[k] for k in ("known", "up")} == {
        "known": True,
        "up": True,
    }
    await report(hub, "macbook", ago_s=machines.DOWN_S + 5)
    st = await machines.host_state(hub.db, "macbook")
    assert (st["known"], st["up"], st["label"]) == (True, False, "MacBook") and st["since"]


async def test_down_says_why_for_a_running_or_paused_team_and_never_for_a_stopped_one():
    down = {"label": "MacBook", "since": "2026-12-01T20:00:00.000Z"}
    for status in ("running", "paused"):
        got = tstatus.derive(status, ["busy"], None, down)
        assert (got["key"], got["label"], got["reason"]) == (
            "down",
            "Down",
            "MacBook asleep or offline",
        )
        assert got["since"] == down["since"]
    assert tstatus.derive("stopped", [], None, down)["key"] == "stopped"
    assert tstatus.derive("running", ["busy"], None, None)["key"] == "working"


async def test_the_wizard_offers_a_machine_once_its_supervisor_reported(hub):
    c = await login(hub)
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert 'value="macbook" disabled' in wiz and "scripts/setup-macbook.sh --teams" in wiz
    assert 'value="mini" checked>' in wiz  # the default
    await report(hub, "macbook")
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert 'value="macbook" disabled' not in wiz and ">online<" in wiz
    await report(hub, "macbook", ago_s=600)
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert (
        'value="macbook" disabled' not in wiz and "asleep or offline since" in wiz
    )  # still offered: its run waits


async def test_a_team_cannot_be_made_on_a_machine_nobody_has_set_up(hub):
    r = await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=spec(host="macbook"))
    assert r.status_code == 422 and "no team-supervisor has reported from macbook" in r.text
    await report(hub, "macbook")
    r = await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=spec(host="macbook"))
    assert r.status_code == 201, r.text


async def test_a_team_on_a_sleeping_machine_shows_down_and_its_members_offline(hub):
    t = await macbook_team(hub)
    c = await login(hub)
    ctl = lambda: c.get("/dashboard/fragments/teams/kg2/controls")  # noqa: E731
    assert "Down" not in (await ctl()).text  # reporting: as before
    await report(hub, "macbook", ago_s=machines.DOWN_S + 30)
    html = (await ctl()).text
    assert 'class="t-pill p-down"' in html and "MacBook asleep or offline" in html
    page = (await c.get("/dashboard/agents/teams/kg2")).text
    assert "p-down" in page
    await report(hub, "macbook")  # it woke: the team is as it was
    assert "p-down" not in (await ctl()).text
    assert (await t.call("owner", "GET", "/v1/teams/kg2")).json()["status"] == "running"


async def test_resume_and_stop_wait_for_the_machine_to_be_open(hub):
    t = await macbook_team(hub)
    await report(hub, "macbook", ago_s=machines.DOWN_S + 30)
    for action in ("pause", "stop"):
        r = await t.call("owner", "POST", f"/v1/teams/kg2/{action}")
        assert r.status_code == 409 and f"MacBook is asleep: {action} when it is open" in r.text, (
            r.text
        )
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='stopped' WHERE id='kg2'")
    r = await t.call("owner", "POST", "/v1/teams/kg2/start")
    assert r.status_code == 409 and "MacBook is asleep: start when it is open" in r.text
    assert (
        await hub.db.fetchone(
            "SELECT 1 FROM provision_runs WHERE action IN ('start','stop','pause') AND team_id='kg2'"
        )
        is None
    )
    await report(hub, "macbook")
    assert (
        await t.call("owner", "POST", "/v1/teams/kg2/start")
    ).status_code == 202  # accepted: a run for the host


async def test_a_supervisor_reaches_only_its_own_machines_runs(hub):
    mini = await supervisor(hub, "team-provisioner", "mini")
    mac = await supervisor(hub, "team-provisioner-macbook", "macbook")
    await report(hub, "macbook")
    t = await make_team(hub, host="macbook")  # a create run for a MacBook team
    other = spec(id="mini-team", name="Mini Team", host="mini", home_dir="/Users/x/dev/mt")
    assert (
        await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=other)
    ).status_code == 201

    async def runs(h: dict[str, str], host: str) -> list[str]:
        r = await hub.client.get(f"/v1/provision-runs?state=requested&host={host}", headers=h)
        assert r.status_code == 200, r.text
        return [x["team_id"] for x in r.json()["runs"]]

    assert await runs(mac, "macbook") == ["kg2"]
    assert await runs(mac, "mini") == ["kg2"], "asking for another host does not widen what it sees"
    assert await runs(mini, "macbook") == ["mini-team"]
    assert sorted(await runs(hub.h(hub.admin), "")) == [
        "kg2",
        "mini-team",
    ]  # the owner sees every host
    rows = await hub.db.fetchall("SELECT run_id, team_id FROM provision_runs WHERE step='_run'")
    by_team = {r["team_id"]: r["run_id"] for r in rows}
    for who, mine, theirs in ((mac, "kg2", "mini-team"), (mini, "mini-team", "kg2")):
        assert (
            await hub.client.get(f"/v1/provision-runs/{by_team[theirs]}/spec", headers=who)
        ).status_code == 403
        assert (
            await hub.client.post(f"/v1/provision-runs/{by_team[theirs]}/claim", headers=who)
        ).status_code == 403
        assert (
            await hub.client.get(f"/v1/provision-runs/{by_team[mine]}/spec", headers=who)
        ).status_code == 200
        assert (
            await hub.client.post(f"/v1/provision-runs/{by_team[mine]}/claim", headers=who)
        ).status_code == 200
    assert t  # (the MacBook team exists)


async def test_a_supervisor_makes_member_identities_for_its_own_machines_teams_only(hub):
    mac = await supervisor(hub, "team-provisioner-macbook", "macbook")
    mini = await supervisor(hub, "team-provisioner", "mini")
    await report(hub, "macbook")
    t = await make_team(hub, host="macbook")
    reserve = {
        "agent_id": "kg2-engineer-9",
        "role_title": "x",
        "role_key": "engineer",
        "parent_agent_id": "kg2-lead-1",
        "model": "sonnet",
    }
    assert (await t.call("owner", "POST", "/v1/teams/kg2/members", json=reserve)).status_code == 201
    body = {
        "id": "kg2-engineer-9",
        "kind": "claude_code",
        "tier": "local",
        "scopes": ["hub:read", "hub:send", "hub:tasks"],
    }
    r = await hub.client.post("/v1/agents", headers=mini, json=body)
    assert r.status_code == 403 and "serves another machine" in r.text
    r = await hub.client.post("/v1/agents", headers=mac, json={**body, "machine": "mini"})
    assert r.status_code == 403 and "serves another machine" in r.text
    r = await hub.client.post("/v1/agents", headers=mac, json={**body, "machine": "macbook"})
    assert r.status_code == 201, r.text


def test_setup_macbook_has_an_opt_in_teams_step():
    from pathlib import Path

    s = (Path(__file__).resolve().parents[2] / "scripts" / "setup-macbook.sh").read_text()
    assert "--teams) TEAMS=1" in s and 'if [ "$TEAMS" = 1 ]' in s
    assert "team-provisioner-$MACHINE" in s and "install-team-supervisor.sh" in s
    assert "caffeinate" not in s.replace("no caffeinate", "")  # it runs only while the Mac is awake
