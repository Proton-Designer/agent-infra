# ruff: noqa: F811
"""Reviewer 4: facts about main that the proposed changes to cards must respect. All pass on 788d60bd (they state what IS)."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.auth.tokens import in_seconds
from hub.console import loose
from hub.db.util import new_id, now
from hub.delivery import tasks as dtasks
from hub.gates import evidence
from hub.teams import derive, directives, discipline, truth, waitmetrics
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_derive_parents import family
from tests.teams.test_repro_F_pipeline import E2, block, move, stage_of
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401


@pytest.mark.parametrize("door", ["unblock_task", "update_task"])
async def test_a_block_on_ayman_is_a_note_not_a_lock_the_holder_opens_it_alone(hub, repo, door):
    t = await setup(hub, repo)
    k = await card(hub, t, "Needs his yes", "in_progress")
    await block(t, k)
    if door == "unblock_task":
        r = await t.call("e1", "POST", f"/v1/tasks/{k}/unblock", json={"note": "going ahead"})
    else:
        r = await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "working"})
    assert r.status_code == 200 and await state_of(hub, k) == "working"
    who = await hub.db.fetchone("SELECT resolved_by FROM task_blockers WHERE task_id=?", (k,))
    assert who["resolved_by"] == E1  # today the record at least says who did it


async def test_a_note_posted_by_system_is_evidence_if_it_starts_with_merged(hub, repo):
    """Danger for auto-unblock and auto-park: the hub's own note must never begin with an agent's words."""
    t = await setup(hub, repo)
    k = await card(hub, t, "No evidence", "in_progress")
    assert (await evidence.proof(hub.db, k, E1)).startswith("no evidence")
    async with hub.db.write() as c:
        await dtasks._record_update(c, k, "system", "working", "merged nothing, words of an agent", None)
    assert await evidence.proof(hub.db, k, E1) == ""


async def _day(hub):
    d0 = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=1)
    return (await waitmetrics.team_day(hub.db, "kg2", d0))["agents"][E1]["waiting_h"]


async def test_a_parked_card_counts_as_waiting_24_hours_a_day(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Parked", "in_progress")
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET created_at=? WHERE id=?", (in_seconds(-9 * 86400), k))
    assert await truth.settle(hub.db, None, "ayman", k, "park")
    assert await _day(hub) >= 23.9


async def test_a_card_finished_through_update_task_never_stops_counting_as_waiting(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Done by MCP", "in_progress")
    assert (await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "completed"})).status_code == 200
    later = datetime.now(UTC) + timedelta(days=5)  # a whole day, five days after it was finished
    day = await waitmetrics.team_day(hub.db, "kg2", later, now=later + timedelta(days=2))
    assert await state_of(hub, k) == "completed" and day["agents"][E1]["waiting_h"] >= 23.9


async def test_ok_control_a_card_finished_through_move_task_does_stop(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Done by stage", "in_progress")
    assert (await move(t, "e1", k, "complete")).status_code == 200
    later = datetime.now(UTC) + timedelta(days=5)
    day = await waitmetrics.team_day(hub.db, "kg2", later, now=later + timedelta(days=2))
    assert day["agents"][E1]["waiting_h"] == 0


async def test_a_member_whose_only_card_is_in_the_backlog_passes_as_tracked(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Parked", "in_progress")
    assert await truth.settle(hub.db, None, "ayman", k, "park")
    r = await hub.db.fetchone("SELECT assignee_id FROM tasks WHERE message_id=?", (k,))
    assert r["assignee_id"] == E1 and await discipline._has_open_task(hub.db, E1)


async def test_a_parent_cannot_be_parked_and_does_not_follow_parked_children(hub, repo, monkeypatch):
    monkeypatch.setattr(derive, "ON", True)
    t = await setup(hub, repo)
    parent, (one, two) = await family(hub, t)
    for k in (one, two):
        assert (await move(t, "e1", k, "in_progress")).status_code == 200
    assert not await truth.settle(hub.db, None, "ayman", parent, "park")
    for k in (one, two):
        assert await truth.settle(hub.db, None, "ayman", k, "park")
    await derive.run(hub.db)
    assert (await state_of(hub, one), await state_of(hub, two), await state_of(hub, parent)) == ("submitted", "submitted", "working")


async def test_leaving_and_reentering_review_throws_away_the_reviewers_reruns(hub, repo):
    """Why a block from review must not write the state: P5 counts re-runs only since the newest move to review."""
    t = await setup(hub, repo)
    k = await card(hub, t, "In review", "review", "x")
    async with hub.db.write() as c:
        await c.execute("INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at) VALUES ('e',?,'s','cmd','make check',0,'r','h',0,?)", (E2, now()))
    note = "ran: make check => 0"
    assert await evidence.rerun(hub.db, E2, k, note) == ""
    await asyncio.sleep(0.01)
    assert (await move(t, "lead", k, "in_progress")).status_code == 200
    assert (await move(t, "e1", k, "review")).status_code == 200
    assert "not in the reviewer's ledger" in await evidence.rerun(hub.db, E2, k, note)


async def test_canceling_open_cards_makes_a_directive_look_finished(hub, repo):
    """What 'archiving a team cancels its open cards' would do to the directive's progress."""
    t = await setup(hub, repo)
    a, b = await card(hub, t, "one", "review", "x"), await card(hub, t, "two", "in_progress")
    assert (await move(t, "e1", a, "complete")).status_code == 200
    async with hub.db.write() as c:
        await c.execute("INSERT INTO goals(id,title,owner_id,status,created_at,updated_at) VALUES ('g','G','ayman','active',?,?)", (now(), now()))
        await c.execute("UPDATE tasks SET goal_id='g' WHERE message_id IN (?,?)", (a, b))
    assert await directives._progress(hub.db, "g") == {"done": 1, "total": 2}
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET state='canceled' WHERE message_id=?", (b,))
    assert await directives._progress(hub.db, "g") == {"done": 1, "total": 1}


async def test_the_500_cut_is_over_all_teams_and_the_tasks_page_already_has_the_right_query(hub, repo):
    """Finished cards of one (even archived) team hide another team's blocked card from the cross-team list; the Tasks page keeps it."""
    t = await setup(hub, repo)
    k = await card(hub, t, "Old and blocked", "in_progress")
    await block(t, k)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET updated_at=? WHERE message_id=?", (in_seconds(-30 * 86400), k))
        await c.execute("INSERT INTO teams(id,name,host,status,created_at,updated_at) VALUES ('gone','Gone','mini','archived','x','x')")
        for _ in range(500):
            i = new_id()
            await c.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,'task','d',?)", (i, room, E1, in_seconds(0)))
            await c.execute("INSERT INTO tasks(message_id,state,team_id,title,updated_at) VALUES (?,'canceled','gone','d',?)", (i, in_seconds(0)))
    assert (await t.call("owner", "GET", "/v1/tasks?stage=blocked")).json()["tasks"] == []
    assert await stage_of(t, k) == "blocked"  # its own team's board: under 1,000 cards
    v = await loose.loose_tasks(hub.db)
    assert k in json.dumps(v, default=str)


async def test_the_lead_cannot_cancel_a_card_it_did_not_post(hub, repo):
    """The weekly list and the "untouched" line both ask the lead to cancel; update_task (the only door) refuses."""
    t = await setup(hub, repo)
    r = await t.call("owner", "POST", "/v1/teams/kg2/tasks", json={"title": "Posted by Ayman", "assignee": E1})
    got = await t.call("lead", "PUT", f"/v1/tasks/{r.json()['id']}", json={"state": "canceled", "note": "replaced"})
    stage = await move(t, "lead", r.json()["id"], "canceled")
    assert (got.status_code, stage.status_code) == (403, 422)


async def test_the_gate_and_stats_when_a_backlog_card_would_be_completed_by_the_lead(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Done elsewhere", "backlog")
    assert (await move(t, "lead", k, "complete", note="done elsewhere")).status_code == 409
    assert (await evidence.proof(hub.db, k, "kg2-lead-1")).startswith("no evidence")  # allowed or not, the gate has nothing to show
