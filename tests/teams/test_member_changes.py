# ruff: noqa: F811
"""TEAM-MEMBERS-UI, the hub's side: adding and removing a member of an existing team says it in the room, hands its open work back,
and on an adopted team marks what the host may run."""

from __future__ import annotations

from typing import Any

import pytest

from hub.teams import service
from tests.teams.conftest import hub, make_team  # noqa: F401
from tests.teams.test_adopted_hub import adopted

pytestmark = pytest.mark.asyncio


async def lines(hub: Any, team: str) -> list[tuple[str, str | None]]:
    rows = await hub.db.fetchall(
        "SELECT m.body, m.mentions FROM messages m JOIN teams t ON t.room_id=m.room_id"
        " WHERE t.id=? AND m.sender_id='system' ORDER BY m.seq",
        (team,),
    )
    return [(r["body"], r["mentions"]) for r in rows]


def new(parent: str, **kw: Any) -> dict[str, Any]:
    return {
        "role_title": "Engineer 3",
        "role_key": "engineer",
        "model": "sonnet",
        "parent_agent_id": parent,
        **kw,
    }


async def test_a_new_member_and_a_removed_one_are_said_and_the_work_goes_back(hub):
    t = await make_team(hub)
    r = await t.call("owner", "POST", "/v1/teams/kg2/members", json=new("kg2-lead-1"))
    assert r.status_code == 201, r.text
    aid = r.json()["agent_id"]
    assert r.json()["managed"] is False  # a managed team: the flag means nothing there
    assert (await lines(hub, "kg2"))[-1][0] == "Engineer 3 joined under Team lead."
    under = await t.call(
        "owner", "POST", "/v1/teams/kg2/members", json=new(aid, role_title="Intern")
    )
    await hub.make(
        aid, scopes=["hub:read", "hub:send", "hub:tasks"]
    )  # the host would have made its identity
    ids = {}
    for key, state in (("work", "working"), ("review", "review"), ("done", "completed")):
        made = await t.call(
            "owner", "POST", "/v1/teams/kg2/tasks", json={"title": key, "assignee": aid}
        )
        ids[key] = made.json()["id"]
        async with hub.db.write() as c:
            await c.execute("UPDATE tasks SET state=? WHERE message_id=?", (state, ids[key]))
    r = await t.call("owner", "DELETE", f"/v1/teams/kg2/members/{aid}")
    assert r.status_code == 204, r.text
    rows = await hub.db.fetchall("SELECT message_id, state, assignee_id FROM tasks")
    got = {r["message_id"]: (r["state"], r["assignee_id"]) for r in rows}
    assert got[ids["work"]] == ("submitted", None)
    assert got[ids["review"]] == (
        "review",
        None,
    )  # finished work waiting for a verdict keeps its stage
    assert got[ids["done"]] == ("completed", aid)  # history stays
    body, mention = (await lines(hub, "kg2"))[-1]
    assert body == "Engineer 3 was removed; its reports moved under Team lead." and mention is None
    members = (await t.call("owner", "GET", "/v1/teams/kg2")).json()["members"]
    assert (
        next(m for m in members if m["agent_id"] == under.json()["agent_id"])["parent_agent_id"]
        == "kg2-lead-1"
    )


async def test_a_team_is_never_grown_past_what_its_host_accepts(hub, monkeypatch):
    t = await make_team(hub)
    monkeypatch.setattr(service, "HOST_MAX_MEMBERS", 3)
    r = await t.call("owner", "POST", "/v1/teams/kg2/members", json=new("kg2-lead-1"))
    assert r.status_code == 422 and "at most 3 agents" in r.text


async def test_on_an_adopted_team_only_what_the_hub_adds_is_the_host_s(hub):
    await hub.make("lead-x")
    c, h = hub.client, hub.h(hub.admin)
    assert (await c.post("/v1/teams", headers=h, json=adopted())).status_code in (200, 201)
    assert (await c.post("/v1/teams/agent-hub/room/sync", headers=h)).status_code == 200
    r = await c.post("/v1/teams/agent-hub/members", headers=h, json=new("lead-x"))
    assert r.status_code == 201, r.text
    hosted = r.json()["agent_id"]
    assert hosted == "agent-hub-engineer-2" and r.json()["managed"] is True
    members = (await c.get("/v1/teams/agent-hub", headers=h)).json()["members"]
    assert {m["agent_id"]: m["managed"] for m in members} == {
        "lead-x": False, "agent-hub-eng1": False, hosted: True,
    }  # fmt: skip
    # removing one of its own changes records only, and the lead is asked to stop it
    assert (
        await c.delete("/v1/teams/agent-hub/members/agent-hub-eng1", headers=h)
    ).status_code == 204
    body, mention = (await lines(hub, "agent-hub"))[-1]
    assert "Its session keeps running: lead-x, stop it." in body and "lead-x" in (mention or "")
    # archiving it now has something on the host to stop and revoke
    r = await c.delete("/v1/teams/agent-hub", headers=h)
    assert r.status_code in (200, 202), r.text
    assert await hub.db.fetchone(
        "SELECT 1 FROM provision_runs WHERE team_id='agent-hub' AND action='archive' AND state='requested'"
    )


async def test_a_team_lead_cannot_make_an_adopted_team_s_host_start_anything(hub):
    lead = await hub.make("lead-x", scopes=["hub:read", "hub:send", "hub:tasks", "hub:directives"])
    c, h = hub.client, hub.h(hub.admin)
    assert (await c.post("/v1/teams", headers=h, json=adopted())).status_code in (200, 201)
    before = await hub.db.fetchone("SELECT COUNT(*) AS n FROM provision_runs")
    r = await c.post("/v1/teams/agent-hub/members", headers=hub.h(lead), json=new("lead-x"))
    assert r.status_code == 403 and "only the owner" in r.text, r.text
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM team_members WHERE managed=1"))[
        "n"
    ] == 0
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM provision_runs"))["n"] == before["n"]


async def test_a_member_that_did_not_start_fails_the_run_not_the_team(hub):
    t = await make_team(hub)

    async def pending() -> list[tuple[str, str]]:
        rows = await hub.db.fetchall(
            "SELECT run_id, action FROM provision_runs WHERE team_id='kg2' AND step='_run' AND state='requested' ORDER BY rowid"
        )
        return [(r["run_id"], r["action"]) for r in rows]

    async def finish(run: str, result: str, detail: str | None = None) -> None:
        assert (await t.call("owner", "POST", f"/v1/provision-runs/{run}/claim")).status_code == 200
        r = await t.call(
            "owner",
            "POST",
            f"/v1/provision-runs/{run}/finish",
            json={"state": result, "detail": detail},
        )
        assert r.status_code == 200, r.text

    for run, _ in await pending():
        await finish(run, "succeeded")  # the create run: the team runs
    assert (
        await t.call("owner", "POST", "/v1/teams/kg2/members", json=new("kg2-lead-1"))
    ).status_code == 201
    run, action = (await pending())[-1]  # the rows are a log: the newest request is the add's
    assert action == "edit"
    await finish(run, "failed", "added but not up: kg2-engineer-3")
    assert (await t.call("owner", "GET", "/v1/teams/kg2")).json()["status"] == "running"
    said = await hub.db.fetchone(
        "SELECT detail FROM provision_runs WHERE run_id=? AND step='_run' AND state='failed'",
        (run,),
    )
    assert "not up" in said["detail"]
