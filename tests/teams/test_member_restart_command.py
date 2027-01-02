"""MEMBER-RESTART, the hub's side: who may ask, who is never a target, and one run for the team's host."""

from __future__ import annotations

from tests.teams.conftest import hub, make_team  # noqa: F401

E1, E2, LEAD = "kg2-engineer-1", "kg2-engineer-2", "kg2-lead-1"


async def sql(hub, statement: str, *args: object) -> None:  # noqa: F811
    async with hub.db.write() as c:
        await c.execute(statement, args)


async def ready(hub):  # noqa: F811
    team = await make_team(hub)
    await sql(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    return team


async def restart(team, who: str = "lead", agent: str = E1):
    return await team.call(who, "POST", f"/v1/teams/kg2/members/{agent}/restart")


async def runs(hub) -> int:  # noqa: F811
    row = await hub.db.fetchone(
        "SELECT COUNT(*) AS n FROM provision_runs WHERE action='member_restart'"
    )
    return row["n"]


async def test_the_owner_or_the_teams_own_lead_asks_and_the_host_gets_one_run(hub):  # noqa: F811
    team = await ready(hub)
    for who in ("e1", "e2", "director", "outsider", "lead_b", "noscope"):
        assert (await restart(team, who)).status_code in (403, 404), who
    assert await runs(hub) == 0
    r = await restart(team, "lead")
    assert r.status_code == 200, r.text
    run = r.json()["run"]
    assert (run["action"], run["state"]) == ("member_restart", "requested")
    r = await restart(team, "owner", E2)
    assert r.status_code == 409 and "still in progress" in r.text, r.text
    said = await hub.db.fetchone("SELECT detail FROM audit_log WHERE action='team.member_restart'")
    assert said is not None and E1 in said["detail"]


async def test_never_the_lead_a_stranger_an_adopted_team_or_one_that_is_not_running(hub):  # noqa: F811
    team = await ready(hub)

    async def refused(words: str, status: int = 409, who: str = "owner", agent: str = E1) -> None:
        r = await restart(team, who, agent)
        assert r.status_code == status and words in r.text, (words, r.text)

    await refused("the lead is not restarted", agent=LEAD)
    await refused("the lead is not restarted", who="lead", agent=LEAD)
    await refused("no such member", 404, agent="nobody")
    for state in ("paused", "stopped"):
        await sql(hub, "UPDATE teams SET status=? WHERE id='kg2'", state)
        await refused(f"the team is {state}")
    await sql(hub, "UPDATE teams SET status='running', mode='adopted' WHERE id='kg2'")
    await refused("adopted")
    assert await runs(hub) == 0
