# ruff: noqa: F811
"""Investigator F, item 19: more variants (assertions = what should hold; test_ok_* hold today)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from hub.delivery import briefing
from hub.teams import discipline, forgotten, sweep, truth
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_repro_F_pipeline import E2, LEAD, age, block, move, said_since, seq, stage_of
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401


async def test_ok_control_the_same_sweep_does_tell_the_lead_of_an_idle_card_in_progress(hub, repo):
    """Control for test_a_*: same harness, same age, only NOT blocked: the lead is told."""
    t = await setup(hub, repo)
    k = await card(hub, t, "Old and in progress", "in_progress")
    await age(hub, k, 31)
    at = await seq(hub)
    # the age helper leaves the member "active" (it just called): judged a day later it is idle
    await forgotten.sweep(hub.db, hub.app.state, datetime.now(UTC) + timedelta(days=1))
    assert await said_since(hub, at, k)


async def test_a_blocked_card_seen_a_day_later_too(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Old and blocked", "in_progress")
    await block(t, k)
    await age(hub, k, 31)
    at = await seq(hub)
    await forgotten.sweep(hub.db, hub.app.state, datetime.now(UTC) + timedelta(days=1))
    await discipline.sweep(hub.db, hub.app.state, datetime.now(UTC) + timedelta(days=1))
    assert await said_since(hub, at, k)


async def test_a_my_own_blocked_card_is_in_my_session_start_and_my_briefing(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Mine, blocked", "in_progress")
    await block(t, k, "agent", E2)
    a = k in (await discipline.brief(hub.db, E1))["text"]
    b = k in str(await briefing.build(hub.db, E1))
    c = k in (await discipline.brief(hub.db, LEAD))["text"]
    assert {"holder start": a, "holder briefing": b, "lead start": c} == {"holder start": True, "holder briefing": True, "lead start": True}


async def test_c_the_backlog_i_hold_is_in_my_session_start(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waiting in my backlog", "backlog")
    assert k in (await discipline.brief(hub.db, E1))["text"]


async def test_c_work_sent_to_a_busy_member_waits_in_the_backlog(hub, repo):
    t = await setup(hub, repo)
    ids = []
    for n in range(3):
        r = await t.call("lead", "POST", "/v1/pipeline/dispatch", json={"to": E1, "title": f"Job {n}"})
        assert r.status_code == 200, r.text
        ids.append(r.json()["task_id"])
    assert [await state_of(hub, k) for k in ids] == ["working", "submitted", "submitted"]


async def test_e_an_agent_outside_the_team_can_hold_a_card(hub, repo):
    """A cloud agent, a persona or a hired reviewer that is not a team member."""
    t = await setup(hub, repo)
    await hub.make("cloud-1", scopes=["hub:read", "hub:send", "hub:tasks"])
    r = await t.call("lead", "POST", "/v1/teams/kg2/tasks", json={"title": "Built in the cloud", "assignee": "cloud-1"})
    assert r.status_code == 201, r.text


async def test_d_what_happens_to_a_stopped_teams_blocked_card_is_the_same_on_home_and_board(hub, repo):
    from hub.console import needs_card
    t = await setup(hub, repo)
    k = await card(hub, t, "Team stopped", "in_progress")
    await block(t, k)
    async with hub.db.write() as c:
        await c.execute("UPDATE teams SET status='stopped' WHERE id='kg2'")
    async with hub.db.write() as c:  # after the trigger that stamps status_at
        await c.execute("UPDATE teams SET status_at='2026-11-01T00:00:00.000Z' WHERE id='kg2'")
    board = [x["id"] for x in (await t.call("owner", "GET", "/v1/tasks?stage=blocked")).json()["tasks"]]
    home = [r["task_id"] for r in await needs_card.task_rows(hub.db, "ayman", datetime.now(UTC))]
    assert {'board': k in board, 'home': k in home} in ({'board': False, 'home': False}, {'board': True, 'home': True})


async def test_b_canceling_the_work_it_waited_for(hub, repo):
    t = await setup(hub, repo)
    a, b = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await t.call("lead", "POST", f"/v1/tasks/{a}/reassign", json={"assignee": E2})
    await block(t, b, "agent", E2, reason=f"waits for card {a}")
    at = await seq(hub)
    assert (await t.call("e2", "PUT", f"/v1/tasks/{a}", json={"state": "canceled"})).status_code == 200
    await sweep.sweep_once(hub.app.state)
    await truth.sweep(hub.db, hub.app.state)
    assert await stage_of(t, b) != "blocked" or await said_since(hub, at, b)


async def test_ok_unblocking_moves_the_card_and_tells_its_holder(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Unblocked by hand", "in_progress")
    await block(t, k, "agent", E2)
    at = await seq(hub)
    assert (await t.call("e2", "POST", f"/v1/tasks/{k}/unblock", json={"note": "done"})).status_code == 200
    assert await stage_of(t, k) == "in_progress" and any("Unblocked" in x for x in await said_since(hub, at, k))
    assert (await move(t, "e1", k, "review")).status_code == 200
