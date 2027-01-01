# ruff: noqa: F811
"""A card's priority after it was posted: the lead of its team or Ayman, nobody else; the job line reads who marked it."""

from __future__ import annotations

import json

from tests.console.test_console import HX, login
from tests.teams.conftest import hub, make_team  # noqa: F401
from tests.teams.test_jobline import add, line


async def put(team, who: str, card: str, priority: str):
    return await team.call(who, "PUT", f"/v1/tasks/{card}/priority", json={"priority": priority})


async def urgent(team, card: str) -> str:
    return (await line(team)).json()["cards"][card]["urgent"]


async def rows(hub, card: str) -> list[tuple[str, dict]]:
    got = await hub.db.fetchall(
        "SELECT agent_id, detail FROM audit_log WHERE target=? AND action='task.priority' ORDER BY rowid",
        (card,),
    )
    return [(r["agent_id"], json.loads(r["detail"])) for r in got]


async def test_the_lead_changes_their_teams_card_and_the_job_line_follows(hub):
    team = await make_team(hub)
    card = await add(team, "e1", "by an engineer", priority="urgent")
    assert await urgent(team, card) == "", "the poster is neither Ayman nor a lead"
    r = await put(team, "lead", card, "urgent")  # the lead confirms it
    assert r.status_code == 200 and r.json()["priority"] == "urgent", r.text
    assert await urgent(team, card) == "lead"
    assert (await put(team, "lead", card, "low")).json()["priority"] == "low"
    assert await urgent(team, card) == ""
    assert await rows(hub, card) == [
        ("kg2-lead-1", {"old": "urgent", "new": "urgent", "by": "lead", "ok": True}),
        ("kg2-lead-1", {"old": "urgent", "new": "low", "by": "lead", "ok": True}),
    ]


async def test_ayman_changes_any_card_and_the_job_line_says_ayman(hub):
    team = await make_team(hub)
    card = await add(team, "lead", "by the lead", priority="urgent")
    assert await urgent(team, card) == "lead"
    assert (await put(team, "owner", card, "urgent")).status_code == 200
    assert await urgent(team, card) == "owner"
    assert (await put(team, "lead", card, "urgent")).status_code == 200  # the last one counts
    assert await urgent(team, card) == "lead"


async def test_an_engineer_another_lead_and_outsiders_cannot(hub):
    team = await make_team(hub)
    other = await make_team(hub, "yy", "Another team")
    card = await add(team, "lead", "work", assignee="kg2-engineer-1", priority="high")
    assert (await put(team, "e1", card, "urgent")).status_code == 403, "not even its own card"
    assert (await put(team, "e2", card, "urgent")).status_code == 403
    assert (await put(other, "lead", card, "urgent")).status_code in (403, 404)
    for who in ("lead_b", "director", "outsider"):
        assert (await put(team, who, card, "urgent")).status_code in (403, 404), who
    assert (await put(team, "noscope", card, "urgent")).status_code == 403
    assert await rows(hub, card) == []
    kept = await hub.db.fetchone("SELECT priority FROM tasks WHERE message_id=?", (card,))
    assert kept["priority"] == "high"


async def test_only_an_open_card_and_a_known_priority(hub):
    team = await make_team(hub)
    card = await add(team, "lead", "work", assignee="kg2-engineer-1")
    assert (await put(team, "lead", card, "asap")).status_code == 422
    assert (await put(team, "lead", "01" + "Z" * 24, "high")).status_code == 404
    r = await team.call("lead", "PUT", f"/v1/tasks/{card}/stage", json={"stage": "canceled", "note": "no"})  # fmt: skip
    assert r.status_code == 200, r.text
    assert (await put(team, "lead", card, "high")).status_code == 409
    assert (await put(team, "owner", card, "high")).status_code == 409


async def test_on_the_card_in_the_console(hub):
    team = await make_team(hub)
    card = await add(team, "lead", "work", priority="high")
    c = await login(hub)
    panel = (await c.get(f"/dashboard/work/tasks/{card}")).text
    assert 'data-qa="task-priority"' in panel and '<option value="high" selected>' in panel
    url = f"/dashboard/work/tasks/{card}/priority"
    assert (await c.post(url, data={"priority": "urgent"})).status_code == 403  # no CSRF header
    r = await c.post(url, data={"priority": "urgent"}, headers=HX)
    assert r.status_code == 200, r.text
    assert await urgent(team, card) == "owner"
    r = await c.post(url, data={"priority": "now"}, headers=HX)
    assert r.status_code == 422 and "priority one of" in r.text
    r = await team.call("lead", "PUT", f"/v1/tasks/{card}/stage", json={"stage": "canceled", "note": "no"})  # fmt: skip
    assert r.status_code == 200, r.text
    assert 'data-qa="task-priority"' not in (await c.get(f"/dashboard/work/tasks/{card}")).text
