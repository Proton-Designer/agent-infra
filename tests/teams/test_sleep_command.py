# ruff: noqa: F811
"""RM-6 step 3a: one member put to sleep by command, by Ayman or its team's own lead, off until a setting names the team; and
what arrives between the host's question and its report still opens it."""

from __future__ import annotations

import pytest

from hub.teams import sleep, wake_rules
from tests.teams.conftest import hub, make_team  # noqa: F401

E1 = "kg2-engineer-1"


async def read(team, who: str = "e1") -> None:
    assert (await team.call(who, "POST", "/v1/inbox/read", json={"up_to_seq": 10**12})).status_code == 200  # fmt: skip


async def sql(hub, statement: str, *args: object) -> None:
    async with hub.db.write() as c:
        await c.execute(statement, args)


async def ready(hub, monkeypatch, teams: str = "kg2"):
    team = await make_team(hub)
    monkeypatch.setattr(hub.app.state.settings, "sleep_command_teams", teams)
    await sql(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    await read(team)
    return team


async def command(team, who: str = "lead", agent: str = E1):
    return await team.call(who, "POST", f"/v1/teams/kg2/members/{agent}/sleep")


@pytest.mark.parametrize("teams", ["", "another, and-one-more"])
async def test_off_for_everybody_unless_the_setting_names_the_team(hub, monkeypatch, teams):
    team = await ready(hub, monkeypatch, teams)
    for who in ("owner", "lead"):
        r = await command(team, who)
        assert r.status_code == 409 and "not switched on for team kg2" in r.text, r.text
    assert await hub.db.fetchone("SELECT 1 FROM provision_runs WHERE action='member_sleep'") is None


async def test_the_owner_or_the_teams_own_lead_asks_and_the_host_gets_one_run(hub, monkeypatch):
    team = await ready(hub, monkeypatch, " other ,kg2")
    for who in ("e1", "e2", "director", "outsider", "lead_b", "noscope"):
        assert (await command(team, who)).status_code in (403, 404), who
    assert await hub.db.fetchone("SELECT 1 FROM provision_runs WHERE action='member_sleep'") is None
    r = await command(team, "lead")
    assert r.status_code == 200, r.text
    assert (r.json()["run"]["action"], r.json()["run"]["state"]) == ("member_sleep", "requested")
    r = await command(team, "owner", "kg2-engineer-2")
    assert r.status_code == 409 and "still in progress" in r.text, r.text
    assert (await command(team, "owner", "nobody")).status_code == 404


async def test_the_hubs_own_reasons_refuse_and_the_answer_says_which(hub, monkeypatch):
    team = await ready(hub, monkeypatch)

    async def refused(words: str) -> None:
        r = await command(team)
        assert r.status_code == 409 and words in r.text, (words, r.text)

    r = await team.call("lead", "POST", f"/v1/dm/{E1}/messages", json={"body": "one thing"})
    assert r.status_code == 201, r.text
    await refused("it has an unread message")
    await read(team)
    r = await team.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "a card", "assignee": E1})  # fmt: skip
    card = r.json()["id"]
    await team.call("e1", "PUT", f"/v1/tasks/{card}/stage", json={"stage": "in_progress"})
    await read(team)
    await refused("it is working on a card")
    await team.call("e1", "PUT", f"/v1/tasks/{card}/stage", json={"stage": "complete"})
    await read(team)
    await sleep.set_mode(hub.db, "agent", E1, sleep.ALWAYS, "ayman")
    await refused("it is set to always on")
    await sleep.set_mode(hub.db, "agent", E1, None, "ayman")
    await sql(hub, "UPDATE teams SET status='paused' WHERE id='kg2'")
    await refused("the team is paused")
    await sql(hub, "UPDATE teams SET status='stopped' WHERE id='kg2'")
    await refused("the team is stopped")
    await sql(hub, "UPDATE teams SET status='running' WHERE id='kg2'")
    await sql(hub, "INSERT INTO asleep(agent_id, host, since) VALUES (?, 'mini', 'x')", E1)
    await refused("it is asleep already")
    assert await hub.db.fetchone("SELECT 1 FROM provision_runs WHERE action='member_sleep'") is None


async def test_the_host_asks_the_hub_again_at_that_moment(hub, monkeypatch):
    team = await ready(hub, monkeypatch)

    async def ask(who: str = "director", host: str = "mini"):
        return await team.call(who, "GET", f"/v1/sleepers/{E1}?host={host}")

    assert (await ask()).json() == {"reasons": []}
    await team.call("lead", "POST", f"/v1/dm/{E1}/messages", json={"body": "news"})
    assert (await ask()).json() == {"reasons": ["it has an unread message"]}
    for who in ("lead", "e1", "noscope"):
        assert (await ask(who)).status_code == 403, who
    assert (await ask(host="elsewhere")).status_code == 404


@pytest.mark.parametrize("came_between", [True, False])
async def test_a_message_between_the_question_and_the_sleep_still_wakes_it(
    hub, monkeypatch, came_between
):
    team = await ready(hub, monkeypatch)
    assert (await team.call("director", "GET", f"/v1/sleepers/{E1}?host=mini")).json()["reasons"] == []  # fmt: skip
    plain = {"body": "no hurry"}  # of itself this waits until the member is next up
    if came_between:
        await team.call("lead", "POST", f"/v1/dm/{E1}/messages", json=plain)
    r = await team.call("director", "PUT", f"/v1/sleepers/{E1}", json={"asleep": True, "host": "mini"})  # fmt: skip
    assert r.status_code == 200, r.text
    if not came_between:  # sent to a sleeper, the same words open nothing
        await team.call("lead", "POST", f"/v1/dm/{E1}/messages", json=plain)
    (only,) = (await team.call("director", "GET", "/v1/sleepers?host=mini")).json()["sleepers"]
    assert only["wake"] == (wake_rules.BUTTON if came_between else None)
