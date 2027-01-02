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


RUNS = '{"services": {"down": []}}'


async def report(hub, host: str, ago_s: float = 0, metrics: str = RUNS) -> None:
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO machines(host, last_report_at, metrics) VALUES (?,?,?)"
            " ON CONFLICT(host) DO UPDATE SET last_report_at=excluded.last_report_at, metrics=excluded.metrics",
            (host, iso(ago_s), metrics),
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
    new = tstatus.derive("provisioning", [], None, down)
    assert (new["key"], new["reason"]) == ("provisioning", "starts when the MacBook wakes")
    assert tstatus.derive("provisioning", [], None, None)["reason"] == ""
    assert tstatus.derive("running", ["busy"], None, None)["key"] == "working"


async def test_a_team_made_on_a_sleeping_machine_says_when_it_starts_on_its_page_and_card(hub):
    await report(hub, "macbook")
    await make_team(hub, host="macbook")
    await report(hub, "macbook", ago_s=600)
    c = await login(hub)
    for url in ("/dashboard/agents/teams/kg2", "/dashboard/fragments/teams-grid"):
        assert "starts when the MacBook wakes" in (await c.get(url)).text, url


async def test_the_wizard_offers_a_machine_once_its_supervisor_reported(hub):
    c = await login(hub)
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert 'value="macbook"' not in wiz and "once its two host services report" in wiz
    assert 'value="mini" checked>' in wiz  # the default
    await report(hub, "macbook")
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert 'value="macbook">' in wiz and ">online<" in wiz
    await report(hub, "macbook", ago_s=600)
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    # it may sleep: still offered, its run waits, and the page says so
    assert 'value="macbook">' in wiz and "asleep: the team starts when it wakes" in wiz


async def test_a_silent_machine_can_be_picked_only_if_it_may_sleep_and_had_its_services(
    hub, monkeypatch
):
    c = await login(hub)

    async def order(team_id: str, host: str = "macbook") -> tuple[int, str]:
        made = spec(id=team_id, name=team_id, host=host, home_dir=f"/Users/x/dev/{team_id}")
        r = await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=made)
        return r.status_code, r.text

    async def refused(team_id: str, why: str, host: str = "macbook") -> None:
        code, text = await order(team_id, host)
        assert code == 422 and why in text, text
        wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
        assert f'value="{host}" disabled' in wiz and why in wiz
        assert "starts when it wakes" not in wiz

    await report(hub, "macbook", 600, '{"services": {"down": ["team-supervisor"]}}')
    await refused("t-lacks", "not running there: team-supervisor")
    await report(hub, "macbook", 600)
    monkeypatch.setattr(machines, "ALWAYS_ON", frozenset({"mini", "macbook"}))
    await refused("t-always", "silent since")  # meant to run always: its silence is a fault
    monkeypatch.undo()
    await report(hub, "mini", 600)
    await refused_own(c, order)
    await report(hub, "mini")

    code, text = await order("t-sleeps")
    assert code == 201, text
    sup = await supervisor(hub, "team-provisioner-macbook", "macbook")  # it wakes and asks
    got = await hub.client.get("/v1/provision-runs?state=requested", headers=sup)
    assert [r["team_id"] for r in got.json()["runs"]] == ["t-sleeps"]


async def test_a_machine_that_says_nothing_of_its_services_can_be_picked_with_a_note(
    hub, monkeypatch
):
    c = await login(hub)

    async def order(team_id: str) -> tuple[int, str]:
        made = spec(id=team_id, name=team_id, host="macbook", home_dir=f"/Users/x/dev/{team_id}")
        r = await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=made)
        return r.status_code, r.text

    async def page() -> str:
        return (await c.get("/dashboard/agents/teams/new", headers=HX)).text

    await report(hub, "macbook", metrics="{}")
    wiz = await page()
    assert 'value="macbook">' in wiz and machines.UNSAID in wiz and machines.ASLEEP not in wiz
    assert (await order("t-older"))[0] == 201
    await report(hub, "macbook", 600, "{}")  # and asleep: both are said
    wiz = await page()
    assert 'value="macbook">' in wiz and f"{machines.ASLEEP}; {machines.UNSAID}" in wiz
    assert (await order("t-older-sleeps"))[0] == 201
    monkeypatch.setattr(machines, "ALWAYS_ON", frozenset({"mini", "macbook"}))
    code, text = await order("t-older-always")  # silent although it should always run: as before
    wiz = await page()
    assert code == 422 and "MacBook: silent since" in text
    assert 'value="macbook" disabled' in wiz and machines.UNSAID not in wiz


async def refused_own(c, order) -> None:
    code, text = await order("t-own", "mini")
    assert code == 422 and "Mac mini: silent since" in text
    wiz = (await c.get("/dashboard/agents/teams/new", headers=HX)).text
    assert 'value="mini" disabled' in wiz and 'value="macbook" checked>' in wiz


async def test_a_third_machine_needs_no_line_in_the_code(hub):
    """It reports in, with the name it gives itself: the wizard, the team, the Agents page and the refusals use it."""
    c = await login(hub)
    sup = await supervisor(hub, "team-provisioner-workbench", "workbench")
    url, new = "/v1/machines/workbench/metrics", "/dashboard/agents/teams/new"

    async def says(**metrics) -> str:
        r = await hub.client.put(url, headers=sup, json={"metrics": {"cores": 8, **metrics}})
        assert r.status_code == 200, r.text
        return (await c.get(new, headers=HX)).text

    wiz = await says(name="Bench <b>1", services={"down": []})
    assert 'value="workbench">' in wiz and "> Workbench " in wiz  # not a name: its id does
    wiz = await says(name="Work bench", services={"down": []})
    assert 'data-name="Work bench"' in wiz and 'value="workbench">' in wiz
    wiz = await says(name="Work bench", services={"down": ["hub-node"]})
    assert 'value="workbench" disabled' in wiz and "not running there: hub-node" in wiz
    made = spec(host="workbench")
    r = await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=made)
    assert r.status_code == 422 and "Work bench: not running there: hub-node" in r.text
    wiz = await says(name="Work bench")  # an older supervisor: no word about its services
    assert 'value="workbench">' in wiz and "an older version runs there" in wiz
    await says(name="Work bench", services={"down": []})
    t = await make_team(hub, host="workbench")
    got = await hub.client.get("/v1/provision-runs?state=requested", headers=sup)
    assert len(got.json()["runs"]) == 1  # its own supervisor is asked to build it
    async with hub.db.write() as w:
        await w.execute("UPDATE teams SET status='running' WHERE id='kg2'")
        await w.execute("UPDATE agents SET machine='workbench' WHERE id='kg2-lead-1'")
    assert "Work bench" in (await c.get("/dashboard/agents")).text
    async with hub.db.write() as w:
        await w.execute("UPDATE machines SET last_report_at=? WHERE host='workbench'", (iso(600),))
    page = (await c.get("/dashboard/agents/teams/kg2")).text
    assert "Work bench asleep or offline" in page
    r = await t.call("owner", "POST", "/v1/teams/kg2/stop")
    assert r.status_code == 409 and "Work bench is asleep" in r.text
    r = await t.call("owner", "PATCH", "/v1/teams/kg2", json={"host": "nowhere"})
    assert r.status_code == 422 and "no team-supervisor has reported from nowhere" in r.text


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


@pytest.mark.guard
def test_setup_macbook_has_an_opt_in_teams_step():
    from pathlib import Path

    s = (Path(__file__).resolve().parents[2] / "scripts" / "setup-macbook.sh").read_text()
    assert "--teams) TEAMS=1" in s and 'if [ "$TEAMS" = 1 ]' in s
    assert "team-provisioner-$MACHINE" in s and "install-team-supervisor.sh" in s
    assert "caffeinate" not in s.replace("no caffeinate", "")  # it runs only while the Mac is awake


async def test_a_supervisors_team_powers_stop_at_its_own_machine(hub):
    """eng1's security review: hub:teams reaches every team, so the MacBook token could stop, delete or sync a Mini team (which the Mini
    then carries out). One gate on the teams router: another machine's team is a 404 on every route that names it."""
    mini = await supervisor(hub, "team-provisioner", "mini")
    mac = await supervisor(hub, "team-provisioner-macbook", "macbook")
    t = await make_team(hub)  # kg2, on the Mini, provisioned and running
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    await report(hub, "macbook")
    mac_team = spec(id="mac1", name="Mac One", host="macbook", home_dir="/Users/x/dev/mac1")
    assert (
        await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=mac_team)
    ).status_code == 201

    calls = (
        ("GET", "/v1/teams/kg2", None),
        ("GET", "/v1/teams/kg2/stats", None),
        ("POST", "/v1/teams/kg2/stop", None),
        ("POST", "/v1/teams/kg2/pause", None),
        ("DELETE", "/v1/teams/kg2", None),
        ("POST", "/v1/teams/kg2/room/sync", None),
        ("PUT", "/v1/teams/kg2/member-state", {}),
        ("GET", "/v1/teams/kg2/provision-runs", None),
        ("GET", "/v1/teams/Knowledge Graph 2.0/provision-runs", None),  # by name too
        ("POST", "/v1/teams/kg2/post", {"text": "hi"}),
    )
    for method, path, body in calls:
        r = await hub.client.request(method, path, headers=mac, json=body)
        assert r.status_code == 404, (method, path, r.status_code, r.text)
    assert (await t.call("owner", "GET", "/v1/teams/kg2")).json()[
        "status"
    ] == "running"  # nothing was done
    assert (
        await hub.db.fetchone(
            "SELECT 1 FROM provision_runs WHERE action IN ('stop','pause','delete') AND team_id='kg2'"
        )
        is None
    )

    # what a team's own machine's supervisor still does
    assert (await hub.client.get("/v1/teams/kg2", headers=mini)).status_code == 200
    assert (await hub.client.post("/v1/teams/kg2/room/sync", headers=mini)).status_code == 200
    assert (await hub.client.get("/v1/teams/mac1", headers=mac)).status_code == 200
    assert (
        await hub.client.get("/v1/teams/mac1", headers=mini)
    ).status_code == 404  # and the other way round

    ids = lambda r: [x["id"] for x in r.json()["teams"]]  # noqa: E731
    assert ids(await hub.client.get("/v1/teams?host=mini", headers=mac)) == [
        "mac1"
    ]  # asking for another host widens nothing
    assert ids(await hub.client.get("/v1/teams", headers=mini)) == ["kg2"]
    assert sorted(ids(await hub.client.get("/v1/teams", headers=hub.h(hub.admin)))) == [
        "kg2",
        "mac1",
    ]  # the owner sees all
    r = await hub.client.post(
        "/v1/teams", headers=mac, json=spec(id="sneak", name="Sneak", host="mini")
    )
    assert r.status_code == 403 and "serves another machine" in r.text
