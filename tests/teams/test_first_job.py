# ruff: noqa: F811
"""NEW-TEAM (item 31): a team can be made together with its first job. The job is there before the host is asked to build the team, so
the lead's kickoff holds it; it reaches the lead as the owner's own directive once the lead exists; a refused job makes no team."""

from __future__ import annotations

from datetime import UTC, datetime

from hub.console.teams_router import _first_job
from hub.teams import delivery
from hub.teams.common import TITLE_MAX
from hub_teams.provision import kickoff_text
from hub_teams.spec import parse_spec, spec_dict_from_hub
from tests.teams.conftest import hub, make_team, spec  # noqa: F401

JOB = {
    "title": "Read the plan",
    "definition_of_done": "The plan is on the board",
    "details": "Start with chapter 2",
}
LEAD = "kg2-lead-1"


async def goals(hub):
    return [dict(r) for r in await hub.db.fetchall("SELECT * FROM goals")]


async def test_the_first_job_is_in_the_kickoff_and_then_reaches_the_lead_as_his_directive(
    hub, tmp_path
):
    t = await make_team(hub, first_job=JOB)
    [g] = await goals(hub)
    assert (g["title"], g["team_id"], g["status"]) == ("Read the plan", "kg2", "active")
    # what the host reads while it builds the team, and the kickoff it writes from that
    asked = await t.call("director", "GET", "/v1/directives?team=kg2")
    team = (await t.call("owner", "GET", "/v1/teams/kg2")).json()
    run = await hub.db.fetchone(
        "SELECT run_id FROM provision_runs WHERE team_id='kg2' AND step='_run'"
    )
    home = tmp_path / "kg2"
    payload = {
        "run": {"id": run["run_id"]},
        "team": {**team, "home_dir": str(home)},
        "members": team["members"],
        "policies": team["policies"],
    }
    parsed = parse_spec(spec_dict_from_hub(payload, asked.json()["directives"]), (tmp_path,))
    assert "- Read the plan (done when: The plan is on the board; due no date)" in kickoff_text(
        parsed
    )
    # the lead exists and the team runs: the sweep hands it over, once
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
    for _ in range(2):
        await delivery.sweep(hub.db, hub.app.state, datetime.now(UTC))
    box = (await t.call("lead", "GET", "/v1/inbox?wait=0&mentions_only=true")).json()["messages"]
    [m] = [m for m in box if (m.get("data") or {}).get("kind") == "directive"]
    assert m["trust"] == "owner_verified" and "Start with chapter 2" in m["content"]


async def test_no_first_job_no_directive(hub):
    await make_team(hub)
    assert await goals(hub) == []


async def test_a_refused_job_makes_no_team(hub):
    for job, why in (
        ({**JOB, "title": "x" * (TITLE_MAX + 1)}, "title"),
        ({**JOB, "definition_of_done": " "}, "definition_of_done"),
        ("read the plan", "object"),
        ({**JOB, "definition_of_done": 5}, "all text"),
        ({**JOB, "details": ["a"]}, "all text"),
    ):
        r = await hub.client.post("/v1/teams", headers=hub.h(hub.admin), json=spec(first_job=job))
        assert r.status_code == 422 and "first_job" in r.text and why in r.text, r.text
    assert await goals(hub) == [] and not await hub.db.fetchone("SELECT 1 FROM teams")


def test_the_title_is_the_first_line_and_nothing_he_typed_is_lost():
    assert _first_job("  \n ", "done") is None
    assert _first_job("Read the plan", " ready ") == {
        "title": "Read the plan",
        "definition_of_done": "ready",
    }
    long = "Read the whole plan of the new company and make a list of what is missing, then ask"
    job = _first_job(long + "\nsecond line", "ready")
    assert job and job["details"] == long + "\nsecond line"
    assert len(job["title"]) <= TITLE_MAX and long.startswith(job["title"].rstrip("…"))
    assert len((_first_job("y" * 300, "ready") or {})["title"]) <= TITLE_MAX
