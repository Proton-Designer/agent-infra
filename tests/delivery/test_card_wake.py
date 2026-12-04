# ruff: noqa: F811
"""HUB-WAIT-METRICS 4: a card assigned to an idle agent wakes it like a DM does. ULM lost ~1.5 h: cards its lead assigned to idle
engineers opened no ladder item, so nothing ever rang them. Reproduced here first: the assigned card is a `task` message in the team
room that names nobody, and admission did not count it as "for" its assignee (only the task's UPDATES were, by thread)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.delivery import ladder
from tests.delivery.conftest import hub  # noqa: F401
from tests.delivery.test_ladder import E1, E2, LEAD, items
from tests.teams.conftest import make_team


async def ready(hub):
    team = await make_team(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='running' WHERE id='kg2'")
        for a in (LEAD, E1, E2):
            await c.execute(
                "INSERT INTO team_member_state(team_id, agent_id, state, reported_at) VALUES ('kg2',?,'idle','x')",
                (a,),
            )
    await ladder.sweep(hub.db)  # the cursor starts here
    return team, datetime.now(UTC)


async def test_a_card_assigned_to_an_idle_engineer_opens_a_ladder_item_for_that_engineer_only(hub):
    team, base = await ready(hub)
    r = await team.call(
        "lead", "POST", "/v1/teams/kg2/tasks", json={"title": "do the thing", "assignee": E1}
    )
    assert r.status_code < 300, r.text
    await ladder.sweep(hub.db, base + timedelta(seconds=5))
    got = await items(hub)
    assert [k for k in got if k[0] == E1], (
        "no ladder item: the assigned card would never ring its assignee"
    )
    assert not [k for k in got if k[0] in (E2, LEAD)]  # the assignee, not the whole team


async def test_a_card_with_no_assignee_rings_nobody_and_a_card_the_assignee_made_for_itself_rings_nobody(
    hub,
):
    team, base = await ready(hub)
    r = await team.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "for whoever"})
    assert r.status_code < 300, r.text
    r = await team.call("e1", "POST", "/v1/teams/kg2/tasks", json={"title": "mine", "assignee": E1})
    assert r.status_code < 300, r.text
    await ladder.sweep(hub.db, base + timedelta(seconds=5))
    assert await items(hub) == {}


async def test_reassigning_a_card_to_an_idle_engineer_rings_the_new_assignee(hub):
    team, base = await ready(hub)
    r = await team.call(
        "lead", "POST", "/v1/teams/kg2/tasks", json={"title": "first E1 then E2", "assignee": E1}
    )
    task = r.json()["id"]
    await ladder.sweep(hub.db, base + timedelta(seconds=5))
    r = await team.call("lead", "POST", f"/v1/tasks/{task}/reassign", json={"assignee": E2})
    assert r.status_code < 300, r.text
    await ladder.sweep(hub.db, base + timedelta(seconds=10))
    assert [k for k in await items(hub) if k[0] == E2], "the new assignee was never rung"
