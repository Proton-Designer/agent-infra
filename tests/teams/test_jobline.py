# ruff: noqa: F811
"""RM-4: what a host's supervisor is told of its teams' cards, for the order of agent-job's queue."""

from __future__ import annotations

import asyncio

from hub.teams import jobline, truth
from tests.teams.conftest import hub, make_team  # noqa: F401


async def add(team, who: str, title: str, **kw) -> str:
    r = await team.call(who, "POST", "/v1/teams/kg2/tasks", json={"title": title, **kw})
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def line(team, who: str = "director", host: str = "mini"):
    return await team.call(who, "GET", f"/v1/job-line?host={host}")


async def test_urgent_counts_when_the_owner_or_a_lead_marked_it(hub):
    team = await make_team(hub)
    mine = await add(team, "owner", "by Ayman", priority="urgent")
    leads = await add(team, "lead", "by the lead", priority="urgent")
    own = await add(team, "e1", "by an engineer", priority="urgent")
    high = await add(team, "lead", "only high", priority="high")
    cards = (await line(team)).json()["cards"]
    assert [cards[c]["urgent"] for c in (mine, leads, own, high)] == ["owner", "lead", "", ""]
    assert not any(cards[c]["waited"] for c in (mine, leads, own, high))


async def test_waited_is_a_missing_verdict_or_another_card_blocked_on_it(hub, monkeypatch):
    team = await make_team(hub)
    monkeypatch.setattr(truth, "ON", True)  # reviews on the card
    reviewed = await add(team, "lead", "in review", assignee="kg2-engineer-1")
    needed = await add(team, "lead", "needed", assignee="kg2-engineer-1")
    waiting = await add(team, "lead", "waits", assignee="kg2-engineer-2")
    plain = await add(team, "lead", "plain", assignee="kg2-engineer-2")
    for body in ({"stage": "in_progress"}, {"stage": "review", "reviewer": "kg2-lead-1"}):
        r = await team.call("e1", "PUT", f"/v1/tasks/{reviewed}/stage", json=body)
        assert r.status_code == 200, r.text
    r = await team.call("e2", "POST", f"/v1/tasks/{waiting}/block", json={"on_kind": "card", "on_id": needed, "reason": "after it"})  # fmt: skip
    assert r.status_code == 200, r.text
    cards = (await line(team)).json()["cards"]
    assert [cards[c]["waited"] for c in (reviewed, needed, waiting, plain)] == [True, True, False, False]  # fmt: skip
    r = await team.call(
        "lead", "POST", f"/v1/tasks/{reviewed}/verdict", json={"verdict": "APPROVE", "note": "read"}
    )
    assert r.status_code == 200, r.text
    cards = (await line(team)).json()["cards"]
    assert cards[reviewed]["waited"] is False, "approved, only its release is left: nobody waits"


async def test_branches_members_and_only_this_host_and_no_text(hub):
    team = await make_team(hub)
    card = await add(team, "lead", "a secret title", assignee="kg2-engineer-1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO card_branches(repo, branch, task_id, agent_id, tip, updated_at) VALUES ('/x/repo','b1',?,?,?,?)",
            (card, "kg2-engineer-1", "a" * 40, "2027-01-01T00:00:00.000Z"),
        )
    got = await line(team)
    assert got.json()["branches"] == {"/x/repo": {"b1": card}}
    assert got.json()["members"]["kg2-engineer-1"] == "kg2"
    assert (
        got.json()["leads"] == {"kg2": "kg2-lead-1"} and got.json()["cards"][card]["team"] == "kg2"
    )
    assert "secret title" not in got.text
    assert (await line(team, host="elsewhere")).json() == {"cards": {}, "branches": {}, "members": {}, "leads": {}, "doing": {}}  # fmt: skip
    assert (await line(team, who="e1")).status_code == 403


async def test_doing_is_the_card_in_progress_the_member_took_up_last(hub, monkeypatch):
    team = await make_team(hub)
    first = await add(team, "lead", "first", assignee="kg2-engineer-1")
    second = await add(team, "lead", "second", assignee="kg2-engineer-1")
    await add(team, "lead", "not taken", assignee="kg2-engineer-2")
    for card in (first, second):
        r = await team.call("e1", "PUT", f"/v1/tasks/{card}/stage", json={"stage": "in_progress"})
        assert r.status_code == 200, r.text
        await asyncio.sleep(0.01)
    assert (await line(team)).json()["doing"] == {"kg2-engineer-1": second}
    monkeypatch.setattr(jobline, "TAKEN_S", 0)
    assert (await line(team)).json()["doing"] == {}, "an old one says nothing about now"
