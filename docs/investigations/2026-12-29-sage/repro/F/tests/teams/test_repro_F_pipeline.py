# ruff: noqa: F811
"""Investigator F, item 19. Each test states what SHOULD hold; a failure on main is the reproduction. `test_ok_*` hold today (guards)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.agents import service as agents
from hub.auth.tokens import in_seconds
from hub.console import loose, needs_card, teams_data
from hub.db.util import new_id
from hub.delivery import reaper
from hub.teams import ask_owner, cardtruth, derive, discipline, pipeline, sweep, truth
from tests.console.test_console import HX, login
from tests.delivery.conftest import hub  # noqa: F401
from tests.teams.test_binding import send
from tests.teams.test_derive import work
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401

E2, LEAD = "kg2-engineer-2", "kg2-lead-1"


async def move(t, who, k, to, **kw):
    return await t.call(who, "PUT", f"/v1/tasks/{k}/stage", json={"stage": to, **kw})


async def block(t, k, kind="owner", on="ayman", who="e1", reason="which plan do you want?"):
    r = await t.call(who, "POST", f"/v1/tasks/{k}/block", json={"on_kind": kind, "on_id": on, "reason": reason})
    assert r.status_code == 200, r.text
    return r


async def stage_of(t, k):
    p = (await t.call("owner", "GET", "/v1/teams/kg2/pipeline?include_complete=all")).json()["stages"]
    return next((s for s, xs in p.items() for x in xs if x["id"] == k), None)


async def age(hub, k, days):
    at = truth._iso(datetime.now(UTC) - timedelta(days=days))
    async with hub.db.write() as c:
        await c.execute("UPDATE tasks SET updated_at=? WHERE message_id=?", (at, k))
        await c.execute("UPDATE task_blockers SET created_at=?, notified_at=? WHERE task_id=?", (at, at, k))


async def seq(hub):
    return (await hub.db.fetchone("SELECT MAX(seq) s FROM messages"))["s"]


async def said_since(hub, at, *needles):
    rows = await hub.db.fetchall("SELECT body, data FROM messages WHERE seq > ?", (at,))
    return [r["body"][:160] for r in rows if any(n in (r["body"] or "") + (r["data"] or "") for n in needles)]


# ---------------------------------------------------------------- c: a parking place
@pytest.mark.parametrize("start", ["in_progress", "blocked", "review"])
async def test_c_the_lead_can_park_a_card_in_the_backlog(hub, repo, start):
    t = await setup(hub, repo)
    k = await card(hub, t, "Park me", "review" if start == "review" else "in_progress", "x")
    if start == "blocked":
        await block(t, k)
    r = await move(t, "lead", k, "backlog", note="not now")
    assert r.status_code == 200, r.text


async def test_c_the_console_offers_only_what_the_hub_does(hub, repo):
    t = await setup(hub, repo)
    con, wrong = await login(hub), []
    for frm, tos in teams_data.MOVES.items():
        for to in tos:
            k = await card(hub, t, f"{frm} {to}", {"blocked": "in_progress", "complete": "review"}.get(frm, frm), "x")
            if frm == "blocked":
                await block(t, k)
            if frm == "complete":
                assert (await move(t, "e1", k, "complete")).status_code == 200
            d = {"stage": to} | ({"on_kind": "owner", "on_id": "ayman", "reason": "x"} if to == "blocked" else {})
            r = await con.post(f"/dashboard/work/teams/kg2/tasks/{k}/move", data=d, headers=HX)
            if r.status_code != 200:
                wrong.append((frm, to, r.status_code))
    assert wrong == []


async def test_c_a_parked_card_with_a_branch_stays_parked(hub, repo, monkeypatch):
    monkeypatch.setattr(derive, "ON", True)
    t = await setup(hub, repo)
    k = await card(hub, t, "Started, then parked", "backlog")
    await work(t, repo, "engineer-1-p", "p", k)
    assert await state_of(hub, k) == "working"
    assert await truth.settle(hub.db, None, "ayman", k, "park") and await state_of(hub, k) == "submitted"
    await derive.run(hub.db)
    assert await state_of(hub, k) == "submitted"


async def test_c_blocked_straight_to_complete_by_the_owner(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Overtaken by other work", "in_progress")
    await block(t, k)
    assert (await move(t, "owner", k, "complete", note="replaced")).status_code == 200


async def test_c_input_required_without_a_blocker_is_not_a_dead_end(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Asked for input", "in_progress")
    assert (await t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "input_required", "note": "which one?"})).status_code == 200
    seen = await stage_of(t, k)
    assert (await move(t, "e1", k, "in_progress")).status_code == 200  # says yes, does nothing
    got = (await move(t, "e1", k, "review")).status_code
    assert (seen, got) == ("blocked", 200)


async def test_c_a_card_in_review_can_be_blocked(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits for a sign-in to be verified", "review", "x")
    r = await t.call("lead", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "sign in"})
    assert r.status_code == 200, r.text


# ---------------------------------------------------------------- a: who re-checks a blocked card
@pytest.mark.parametrize("kind,on", [("owner", "ayman"), ("agent", E2)])
async def test_a_somebody_is_told_of_a_card_blocked_for_a_month(hub, repo, kind, on):
    t = await setup(hub, repo)
    k = await card(hub, t, "Old and blocked", "in_progress")
    await block(t, k, kind, on)
    await age(hub, k, 31)
    at = await seq(hub)
    await sweep.sweep_once(hub.app.state)
    await truth.sweep(hub.db, hub.app.state)
    assert await said_since(hub, at, k)


async def test_a_the_agent_it_waits_for_sees_it_at_its_next_session_start(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits for engineer 2", "in_progress")
    await block(t, k, "agent", E2)
    assert k in (await discipline.brief(hub.db, E2))["text"]


# ---------------------------------------------------------------- b: a blocker that clears
async def test_b_a_card_can_wait_for_another_card(hub, repo):
    t = await setup(hub, repo)
    a, b = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    r = await t.call("e1", "POST", f"/v1/tasks/{b}/block", json={"on_kind": "card", "on_id": a, "reason": "needs First"})
    assert r.status_code == 200, r.text


async def test_b_the_work_it_waited_for_is_done(hub, repo):
    """The only way today: blocked on the AGENT, with the card's id in the words. Its completion tells the blocked card nothing."""
    t = await setup(hub, repo)
    a, b = await card(hub, t, "First", "in_progress"), await card(hub, t, "Second", "in_progress")
    await t.call("lead", "POST", f"/v1/tasks/{a}/reassign", json={"assignee": E2})
    await block(t, b, "agent", E2, reason=f"waits for card {a}")
    at = await seq(hub)
    assert (await move(t, "e2", a, "complete")).status_code == 200
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, b) != "blocked" or await said_since(hub, at, b)


async def test_b_ayman_answers_an_ask_about_it(hub, repo, monkeypatch):
    monkeypatch.setattr(ask_owner, "ON", True)
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits for Ayman", "in_progress")
    await block(t, k)
    from hub.auth import scopes as sc
    from hub.auth.deps import AuthContext
    me = AuthContext(E1, "sdk_worker", "local", "permanent", None, sc.ALL_SCOPES, "test")
    got = await ask_owner.create(hub.db, hub.app.state, me, f"Card {k}: which plan?", ["A", "B"], "A", 60)
    con = await login(hub)
    assert (await con.post("/dashboard/home/answer", data={"ask_id": got["ask_id"], "choice": 1}, headers=HX)).status_code == 200
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "in_progress"


@pytest.mark.parametrize("how", ["dm", "thread"])
async def test_b_ayman_answers_in_chat(hub, repo, how):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits for Ayman", "in_progress")
    await block(t, k)
    room = (await hub.db.fetchone("SELECT room_id FROM messages WHERE id=?", (k,)))["room_id"]
    if how == "dm":
        r = await t.call("owner", "POST", f"/v1/dm/{E1}/messages", json={"body": f"On {k}: take plan B"})
    else:
        r = await t.call("owner", "POST", f"/v1/rooms/{room}/messages", json={"body": "take plan B", "thread_root": k})
    assert r.status_code == 201, r.text
    at = await seq(hub)
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) == "in_progress" or await said_since(hub, at, k)


async def test_ok_ayman_answers_on_the_home_card(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits for Ayman", "in_progress")
    await block(t, k)
    con = await login(hub)
    row = next(r for r in (await needs_card.task_rows(hub.db, "ayman", datetime.now(UTC))) if r["task_id"] == k)
    from hub.auth import scopes as sc
    from hub.auth.deps import AuthContext
    me = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")
    await needs_card.act(hub.db, hub.app.state, me, k, "answer", {"note": "B", "seen": needs_card.stamp("k", row["seen"])}, datetime.now(UTC), "k")
    assert await stage_of(t, k) == "in_progress" and con


@pytest.mark.parametrize("gone", ["agent", "team"])
async def test_b_what_it_waits_for_is_gone(hub, repo, gone):
    t = await setup(hub, repo)
    k = await card(hub, t, "Waits for something gone", "in_progress")
    if gone == "agent":
        await hub.make("other-1", scopes=["hub:read", "hub:send", "hub:tasks"])
        await block(t, k, "agent", "other-1")
        await agents.revoke(hub.db, "ayman", "other-1")
        await reaper.reap_once(hub.db, hub.app.state.notifier)
    else:
        async with hub.db.write() as c:
            await c.execute("INSERT INTO teams(id,name,host,status,created_at,updated_at) VALUES ('gone','Gone','mini','running','x','x')")
        await block(t, k, "team", "gone")
        async with hub.db.write() as c:
            await c.execute("UPDATE teams SET status='archived' WHERE id='gone'")
    at = await seq(hub)
    await sweep.sweep_once(hub.app.state)
    assert await stage_of(t, k) != "blocked" or await said_since(hub, at, k)


# ---------------------------------------------------------------- owner of the card gone
async def test_e_a_revoked_assignees_open_card_is_released(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Holder revoked", "in_progress")
    await agents.revoke(hub.db, "ayman", E1)
    await reaper.reap_once(hub.db, hub.app.state.notifier)
    r = await hub.db.fetchone("SELECT state, assignee_id FROM tasks WHERE message_id=?", (k,))
    assert (r["state"], r["assignee_id"]) == ("submitted", None)


async def test_e_an_expired_assignees_blocked_card_keeps_state_and_blocker_in_step(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Holder expired while blocked", "in_progress")
    await block(t, k)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (in_seconds(-5), E1))
    await reaper.reap_once(hub.db, hub.app.state.notifier)
    r = await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (k,))
    open_ = await hub.db.fetchone("SELECT 1 FROM task_blockers WHERE task_id=? AND resolved_at IS NULL", (k,))
    left = {"state": r["state"], "open_blocker": bool(open_), "stage": await stage_of(t, k)}
    await t.call("e2", "POST", f"/v1/tasks/{k}/claim")
    left["next_holder_can_hand_in"] = (await move(t, "e2", k, "complete")).status_code
    assert left == {"state": "input_required", "open_blocker": True, "stage": "blocked", "next_holder_can_hand_in": 409} or left[
        "next_holder_can_hand_in"] == 200, left


async def test_e_an_expired_assignees_card_in_review_is_not_left_to_nobody(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Holder expired in review", "review", "x")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (in_seconds(-5), E1))
    await reaper.reap_once(hub.db, hub.app.state.notifier)
    r = await hub.db.fetchone("SELECT a.revoked_at FROM tasks t LEFT JOIN agents a ON a.id=t.assignee_id WHERE t.message_id=?", (k,))
    assert r["revoked_at"] is None, "still assigned to a dead agent"


async def test_e_the_cards_of_an_archived_team_are_closed(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Team archived", "in_progress")
    await block(t, k)
    from hub.teams import provision
    async with hub.db.write() as c:
        await provision.archive_now(c, "kg2", "2026-11-01T00:00:00.000Z")
    await sweep.sweep_once(hub.app.state)
    still = [x["task_id"] for x in (await t.call("owner", "GET", "/v1/needs-you")).json()["items"]]
    assert (await state_of(hub, k), still) == ("canceled", [])


# ---------------------------------------------------------------- d: completed cards
async def test_d_a_card_completed_8_days_ago_has_left_the_board(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Long done", "review", "x")
    assert (await move(t, "e1", k, "complete")).status_code == 200
    await age(hub, k, 8)
    await sweep.sweep_once(hub.app.state)
    p = (await t.call("owner", "GET", "/v1/teams/kg2/pipeline")).json()
    v = await loose.loose_tasks(hub.db)
    mine = (await t.call("owner", "GET", "/v1/tasks?team=kg2&stage=complete")).json()["tasks"]
    where = {"team board": k in [x["id"] for x in p["stages"]["complete"]], "count": p["counts"]["complete"],
             "tasks page count": v["counts"]["complete"], "tasks page": k in [x["id"] for x in v["done"]], "api": len(mine)}
    assert where == {"team board": False, "count": 0, "tasks page count": 0, "tasks page": False, "api": 0}


@pytest.mark.parametrize("view,n", [("pipeline", 1000), ("tasks", 500)])
async def test_d_finished_cards_never_push_a_blocked_one_off(hub, repo, view, n):
    t = await setup(hub, repo)
    k = await card(hub, t, "Old and blocked", "in_progress")
    await block(t, k)
    await age(hub, k, 30)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    async with hub.db.write() as c:
        for _ in range(n):
            i = new_id()
            await c.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES (?,?,?,'task','d',?)", (i, room, E1, in_seconds(0)))
            await c.execute("INSERT INTO tasks(message_id,state,team_id,title,updated_at) VALUES (?,'completed','kg2','d',?)", (i, in_seconds(0)))
    if view == "pipeline":
        assert await stage_of(t, k) == "blocked"
    else:
        got = (await t.call("owner", "GET", "/v1/tasks?team=kg2&stage=blocked")).json()["tasks"]
        assert [x["id"] for x in got] == [k]


# ---------------------------------------------------------------- e: the same thing by another door
async def test_e_a_task_posted_to_the_team_room_is_on_the_teams_board(hub, repo):
    """post_task(room=<team room>) (MCP) and POST messages kind=task: a card of no team, cancelled after a week without a word."""
    from hub.messages import service as messages
    from hub.auth import scopes as sc
    from hub.auth.deps import AuthContext
    from hub.limits import get_limits
    t = await setup(hub, repo)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    me = AuthContext(LEAD, "sdk_worker", "local", "permanent", None, sc.ALL_SCOPES, "test")
    sent = await messages.send_message(hub.db, me, room, "Real work", data={"task": {"title": "Real work", "spec": "", "inputs": []}},
                                       kind="task", task=True, limits=get_limits(hub.app.state))
    k = sent["id"]
    on_board, blockable = await stage_of(t, k), (await t.call("e1", "POST", f"/v1/tasks/{k}/block", json={"on_kind": "owner", "on_id": "ayman", "reason": "x"})).status_code
    await age(hub, k, 8)
    await cardtruth.archive_junk(hub.db)
    assert (on_board, blockable, await state_of(hub, k)) == ("backlog", 200, "submitted")


async def test_ok_one_assignee_and_no_verdict_on_ones_own_card(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Reviewed by lead", "in_progress")
    assert (await move(t, "e1", k, "review", reviewer=E1)).status_code == 422
    assert (await move(t, "e1", k, "review", reviewer=LEAD)).status_code == 200
    # the card is then given to its reviewer: the request is withdrawn, the verdict refused
    assert (await t.call("owner", "POST", f"/v1/tasks/{k}/reassign", json={"assignee": LEAD})).status_code == 200
    r = await t.call("lead", "POST", f"/v1/tasks/{k}/verdict", json={"verdict": "APPROVE", "note": "ok"})
    assert r.status_code == 403
    cols = [c["name"] for c in await hub.db.fetchall("PRAGMA table_info(tasks)")]
    assert cols.count("assignee_id") == 1


async def test_ok_reassigning_a_card_in_review_does_not_leave_it_unasked_for_ever(hub, repo):
    t = await setup(hub, repo)
    k = await card(hub, t, "Given to its reviewer", "in_progress")
    await move(t, "e1", k, "review", reviewer=LEAD)
    await t.call("owner", "POST", f"/v1/tasks/{k}/reassign", json={"assignee": LEAD})
    await age(hub, k, 2)
    at = await seq(hub)
    await sweep.sweep_once(hub.app.state)
    assert await said_since(hub, at, k)


async def test_e_a_card_whose_repository_is_on_another_machine_follows_git(hub, repo, monkeypatch):
    monkeypatch.setattr(derive, "ON", True)
    t = await setup(hub, repo)
    k = await card(hub, t, "Built on the MacBook or in the cloud", "backlog")
    r = await send(t, "/home/cloud/agent-infra", "engineer-1-c", sha="a" * 40, cards=[k])
    assert r.status_code == 200, r.text
    cards = await derive._cards(hub.db, derive.OPEN, k)
    got = await derive.derive(hub.db, cards[0], await derive._watched(hub.db))
    assert got.to is not None, got.why


