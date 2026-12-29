# ruff: noqa: F811
"""Reviewer 4: the single design (075: task_blockers.until_kind/until_id + one trigger) on a scratch copy of main. Needs the prototype patch."""
from __future__ import annotations

import asyncio

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.db.util import now
from hub.gates import evidence
from hub.teams import ask_owner, derive, pipeline, sweep
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_derive import work
from tests.teams.test_derive_parents import family
from tests.teams.test_repro_F_pipeline import E2, move, stage_of
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401

ME = AuthContext(E1, "claude_code", "local", "permanent", None, sc.ALL_SCOPES, "t")
AYMAN = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "t")


async def wait(t, k, until, on=("agent", E2), who="e1"):
    return await t.call(who, "POST", f"/v1/tasks/{k}/block", json={"on_kind": on[0], "on_id": on[1], "reason": "waits", "until": until})


async def open_rows(hub, k):
    return len(await hub.db.fetchall("SELECT 1 FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,)))


@pytest.mark.parametrize("frm", ["in_progress", "blocked", "review"])
async def test_parked_stays_parked_and_the_next_holder_can_finish_it(hub, repo, monkeypatch, frm):
    monkeypatch.setattr(derive, "ON", True)
    t = await setup(hub, repo)
    k = await card(hub, t, "Park me", "backlog")
    await work(t, repo, "engineer-1-p", "p", k)
    if frm == "review":
        assert (await move(t, "e1", k, "review")).status_code == 200
    if frm == "blocked":
        assert (await wait(t, k, None)).status_code == 200
    assert (await move(t, "lead", k, "backlog")).status_code == 422  # no reason
    assert (await move(t, "lead", k, "backlog", note="not now")).status_code == 200
    await derive.run(hub.db)
    assert await state_of(hub, k) == "submitted" and await open_rows(hub, k) == 1
    assert (await t.call("e1", "POST", f"/v1/tasks/{k}/claim")).status_code == 200
    assert await open_rows(hub, k) == 0
    assert (await move(t, "e1", k, "complete")).status_code == 200


async def test_a_wait_on_a_card_ends_with_it_and_a_ring_is_refused(hub, repo):
    t = await setup(hub, repo)
    a, b = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    assert (await wait(t, b, f"card:{a}")).status_code == 200
    assert (await wait(t, a, f"card:{b}")).status_code == 409
    assert (await wait(t, a, f"card:{a}")).status_code == 409
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, b) == "blocked"
    assert (await move(t, "e1", a, "complete")).status_code == 200
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, b) == "in_progress"


async def test_a_child_cannot_wait_for_its_parent(hub, repo, monkeypatch):
    monkeypatch.setattr(derive, "ON", True)
    t = await setup(hub, repo)
    parent, (one, _) = await family(hub, t)
    assert (await move(t, "e1", one, "in_progress")).status_code == 200
    assert (await wait(t, one, f"card:{parent}")).status_code == 409


@pytest.mark.parametrize("by,left", [("default", "blocked"), ("ayman", "in_progress")])
async def test_only_his_own_answer_ends_a_wait_on_him(hub, repo, monkeypatch, by, left):
    monkeypatch.setattr(ask_owner, "ON", True)
    t = await setup(hub, repo)
    k = await card(hub, t, "Deploy?", "in_progress")
    q = await ask_owner.create(hub.db, hub.app.state, ME, "Deploy?", ["yes", "no"], "yes", 60)
    assert (await wait(t, k, f"ask:{q['ask_id']}", ("owner", "ayman"))).status_code == 200
    assert (await wait(t, await card(hub, t, "x", "in_progress"), f"ask:{q['ask_id']}", ("owner", "ayman"), "lead")).status_code == 404  # not the asker's
    if by == "ayman":
        await ask_owner.answer(hub.db, hub.app.state, AYMAN, q["ask_id"], 0)
    else:
        async with hub.db.write() as c:
            await c.execute("UPDATE owner_asks SET deadline=? WHERE id=?", (now(), q["ask_id"]))
        await ask_owner.sweep(hub.db, hub.app.state)
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == left


async def test_a_card_of_ones_own_does_not_end_a_wait_on_him(hub, repo):
    t = await setup(hub, repo)
    mine, k = await card(hub, t, "Trivial", "in_progress"), await card(hub, t, "Needs his yes", "in_progress")
    await wait(t, k, f"card:{mine}", ("owner", "ayman"))
    assert (await move(t, "e1", mine, "complete")).status_code == 200
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "blocked"


async def test_blocked_from_review_comes_back_to_review_with_the_reruns_kept(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Needs a sign-in", "review", "x")
    async with hub.db.write() as c:
        await c.execute("INSERT INTO evidence(id, agent_id, session, kind, cmd, exit_code, repo, head, dirty, at) VALUES ('e',?,'s','cmd','make check',0,'r','h',0,?)", (E2, now()))
    await asyncio.sleep(0.01)
    assert (await wait(t, k, None, ("owner", "ayman"), "lead")).status_code == 200
    assert await stage_of(t, k) == "blocked"
    assert (await move(t, "e1", k, "complete")).status_code == 409
    await pipeline.unblock_task(hub.db, hub.app.state, AYMAN, k, "signed in")
    assert await stage_of(t, k) == "review" and await evidence.rerun(hub.db, E2, k, "ran: make check => 0") == ""


async def test_no_path_leaves_a_blocker_behind(hub, repo):
    t = await setup(hub, repo)
    for to in ("submitted", "working", "canceled", "completed"):
        k = await card(hub, t, to, "in_progress")
        await wait(t, k, None, ("team", "kg2"), "owner")
        async with hub.db.write() as c:
            await c.execute("UPDATE tasks SET state=? WHERE message_id=?", (to, k))
        assert await open_rows(hub, k) == 0
