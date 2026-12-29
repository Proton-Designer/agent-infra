# ruff: noqa: F811
"""A message that asks somebody to act on a card (hub.delivery.reminders) is looked at again when it is delivered: once its card needs nothing
any more it rings nobody, wherever it waited, and whoever reads it is told so. A card that is taken up again gets its reminders again."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hub.delivery import ladder, quota
from hub.delivery.inbox import fetch_inbox, peek_counts
from hub.messages import attention, system_posts
from hub.teams import derive, discipline, forgotten, truth
from tests.delivery.conftest import hub  # noqa: F401
from tests.delivery.test_wake import NTFY, rig  # noqa: F401
from tests.teams.test_binding import send
from tests.teams.test_reviews import LEAD, say, stage
from tests.teams.test_truth import E1, card, repo, setup, state_of  # noqa: F401

E2 = "kg2-engineer-2"


async def put(hub, sql: str, *args) -> None:
    async with hub.db.write() as c:
        await c.execute(sql, args)


async def tell(hub, to: str, data: dict, text: str = "please act on it") -> int:
    async with hub.db.write() as c:
        _, seq = await system_posts.insert_agent(c, to, text, data)
    return seq


async def rung(hub, who: str) -> int:
    """How many unread messages would ring this agent: what its hooks, its channel and its doorbell go by."""
    n = (await peek_counts(hub.db, who))["for_me"]
    got = await fetch_inbox(hub.db, who, since=None, room=None, mentions_only=True, limit=50)
    assert n == len(got)
    return n


async def read(hub, who: str) -> list[str]:
    got = await fetch_inbox(hub.db, who, since=None, room=None, mentions_only=False, limit=50)
    return [m["content"] for m in got if m["kind"] != "task_update"]


async def clean(hub) -> None:
    await put(hub, "UPDATE members SET last_read_seq=(SELECT COALESCE(MAX(seq), 0) FROM messages)")


# ------------------------------------------------------------------------------------------------ a review that was asked for
async def _new_reviewer(hub, team, task):
    await stage(team, task, "review", reviewer=LEAD)


async def _newer_commit(hub, team, task):
    await put(hub, "UPDATE card_branches SET tip=?, updated_at='2999-01-01T00:00:00Z'", "b" * 40)


async def _blocked(hub, team, task):
    body = {"on_kind": "agent", "on_id": LEAD, "reason": "which port?"}
    assert (await team.call("e1", "POST", f"/v1/tasks/{task}/block", json=body)).status_code == 200


ENDS = {
    "complete": lambda hub, t, k: stage(t, k, "complete", who="lead"),
    "canceled": lambda hub, t, k: stage(t, k, "canceled", who="lead", note="replaced by another card"),
    "failed": lambda hub, t, k: t.call("e1", "PUT", f"/v1/tasks/{k}", json={"state": "failed"}),
    "parked": lambda hub, t, k: stage(t, k, "backlog", who="lead", note="not now"),
    "sent back": lambda hub, t, k: stage(t, k, "in_progress", who="lead"),
    "archived team": lambda hub, t, k: put(hub, "UPDATE teams SET status='archived'"),
    "answered": lambda hub, t, k: say(t, k, "e2", "APPROVE"),
    "blocked": _blocked,
    "another reviewer": _new_reviewer,
    "a newer commit": _newer_commit,
}  # fmt: skip


@pytest.mark.parametrize("end", ENDS)
async def test_a_review_chase_ends_with_what_it_asks_for(hub, repo, end):
    team = await setup(hub, repo)
    task = await card(hub, team, "Chased", "in_progress")
    await send(team, repo, "engineer-1-c", cards=[task])
    await stage(team, task, "review", reviewer=E2)
    await clean(hub)
    data = {"kind": "verdict_chase", "card": task, "tip": "a" * 12}
    await tell(hub, E2, data, "waits for your verdict")
    assert await rung(hub, E2) == 1 and await read(hub, E2) == ["waits for your verdict"]
    await ENDS[end](hub, team, task)
    chased = [m for m in await read(hub, E2) if "waits for your verdict" in m]
    assert chased[0].startswith("[hub: out of date, nothing to do here: card " + task)
    rings = await fetch_inbox(hub.db, E2, since=None, room=None, mentions_only=True, limit=50)
    assert not [m for m in rings if "waits for your verdict" in m["content"]]


async def test_the_request_itself_ends_too_and_a_new_hand_in_makes_it_true_again(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Asked", "in_progress")
    await clean(hub)
    await stage(team, task, "review", reviewer=E2)
    assert await rung(hub, E2) == 1
    await stage(team, task, "in_progress", who="lead")
    assert await rung(hub, E2) == 0
    await stage(team, task, "review")
    assert await rung(hub, E2) == 1  # the same reviewer, asked and not answered: his turn again
    await stage(team, task, "complete", who="lead")
    assert await rung(hub, E2) == 0


# ------------------------------------------------------------------------------------------------ every other kind
KINDS = {  # kind -> (to, the stage the card is in, more data)
    "review_waiting": (LEAD, "review", {}),
    "moved_tip": (LEAD, "review", {"tip": "a" * 12}),
    "forgotten_card": (LEAD, "in_progress", {"assignee": E1}),
    "stale_active_cards": (LEAD, "in_progress", {}),
    "backlog_list": (LEAD, "backlog", {}),
    "blocked_cards": (E2, "blocked", {}),
    "blocker_passed": (LEAD, "blocked", {}),
    "task_blocked": (E2, "blocked", {}),
    "task_sent_back": (E1, "in_progress", {}),
    "task_reassigned": (E1, "in_progress", {}),
    "task_unblocked": (E1, "in_progress", {}),
}


@pytest.mark.parametrize("kind", KINDS)
async def test_every_reminder_ends_with_its_card(hub, repo, kind):
    team = await setup(hub, repo)
    to, at, more = KINDS[kind]
    task = await card(hub, team, "One", at if at != "blocked" else "in_progress")
    if at == "blocked":
        await _blocked(hub, team, task)
    await clean(hub)
    ids = {"cards": [task]} if kind.endswith(("_cards", "_list", "_passed")) else {"card": task}
    await tell(hub, to, {"kind": kind, **ids, **more})
    assert await rung(hub, to) == 1 and await read(hub, to) == ["please act on it"]
    await stage(team, task, "canceled", who="lead", note="replaced")
    assert not [
        m
        for m in await fetch_inbox(hub.db, to, since=None, room=None, mentions_only=True, limit=9)
        if m["from"]["id"] == "system"
    ]
    assert (await read(hub, to))[0].startswith("[hub: out of date")


async def test_cards_whose_holder_is_gone_end_when_somebody_has_them(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Nobody's", "in_progress")
    await stage(team, task, "review")
    await put(hub, "UPDATE tasks SET assignee_id=NULL WHERE message_id=?", task)
    await clean(hub)
    await tell(hub, LEAD, {"kind": "unheld_cards", "cards": [task]})
    assert await rung(hub, LEAD) == 1
    await team.call("lead", "POST", f"/v1/tasks/{task}/reassign", json={"assignee": E2})
    assert await rung(hub, LEAD) == 0


async def test_a_forgotten_card_that_was_handed_on_is_no_longer_that_reminder(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Handed on", "in_progress")
    await clean(hub)
    await tell(hub, LEAD, {"kind": "forgotten_card", "card": task, "assignee": E1})
    await team.call("lead", "POST", f"/v1/tasks/{task}/reassign", json={"assignee": E2})
    assert await rung(hub, LEAD) == 0


async def test_a_daily_list_stands_while_one_of_its_cards_does_and_names_the_others(hub, repo):
    team = await setup(hub, repo)
    a = await card(hub, team, "A", "in_progress")
    b = await card(hub, team, "B", "in_progress")
    await clean(hub)
    await tell(hub, LEAD, {"kind": "stale_active_cards", "cards": [a, b]})
    await stage(team, a, "complete", who="lead")
    assert await rung(hub, LEAD) == 1
    assert (await read(hub, LEAD))[
        0
    ] == f"[hub: partly out of date: card {a} is complete]\nplease act on it"
    await stage(team, b, "complete", who="lead")
    assert await rung(hub, LEAD) == 0


async def test_a_message_that_names_no_card_the_hub_has_always_rings(hub, repo):
    """An agent's own words are never swallowed because their data looks like a reminder's."""
    team = await setup(hub, repo)
    await clean(hub)
    for data in ({"kind": "task_review", "task_id": "my-own-id"}, {"kind": "task_blocked"}):
        r = await team.call(
            "e1", "POST", f"/v1/dm/{E2}/messages", json={"body": "look", "data": data}
        )
        assert r.status_code < 300, r.text
    assert await rung(hub, E2) == 2 and await read(hub, E2) == ["look", "look"]


# ------------------------------------------------------------------------------------------------ rings that waited
async def _ringable(hub, rig, who: str, quiet: bool = True):
    wake = (
        {**NTFY, "quiet_hours": {"start": "11:00", "end": "13:00", "tz": "UTC"}} if quiet else NTFY
    )
    await put(hub, "UPDATE agents SET wake=? WHERE id=?", json.dumps(wake), who)


@pytest.mark.parametrize("finished", [True, False])
async def test_a_ring_held_for_quiet_hours_is_dropped_when_its_card_is_finished(
    hub, repo, rig, finished
):
    team = await setup(hub, repo)
    task = await card(hub, team, "Chased at night", "in_progress")
    await stage(team, task, "review", reviewer=E2)
    await clean(hub)
    await _ringable(hub, rig, E2)
    seq = await tell(hub, E2, {"kind": "verdict_chase", "card": task})
    await rig.d.on_message(seq)
    assert rig.posts == []  # held
    if finished:
        await stage(team, task, "complete", who="lead")
    rig.clock.advance(3600 + 60)
    await rig.d.tick()
    assert len(rig.posts) == (0 if finished else 1)


async def test_a_new_card_canceled_in_quiet_hours_rings_nobody(hub, repo, rig):
    team = await setup(hub, repo)
    await _ringable(hub, rig, E1)
    task = await card(hub, team, "Never mind", "backlog")
    seq = (await hub.db.fetchone("SELECT seq FROM messages WHERE id=?", (task,)))["seq"]
    await rig.d.on_message(seq)
    assert rig.posts == []
    await stage(team, task, "canceled", who="lead", note="not needed")
    rig.clock.advance(3600 + 60)
    await rig.d.tick()
    assert rig.posts == []


async def test_aymans_queued_push_is_dropped_when_the_card_needs_him_no_more(
    hub, repo, rig, monkeypatch
):  # rig: the app's own dispatcher stands still, or by day it pushes these lines by the wall clock
    monkeypatch.setattr(attention, "ON", True)
    monkeypatch.setattr(attention, "TZ", "America/Chicago")
    night = datetime(2026, 11, 26, 8, 30, tzinfo=UTC)  # 02:30 in Dallas
    morning = datetime(2026, 11, 26, 13, 1, tzinfo=UTC)
    hub.app.state.wake._clock = lambda: (
        night
    )  # the hub's own look at them too, whatever the time is now
    team = await setup(hub, repo)
    tasks = [await card(hub, team, f"Card {n}", "in_progress") for n in range(2)]
    for task in tasks:
        body = {"on_kind": "owner", "on_id": "ayman", "reason": "which one?"}
        r = await team.call("e1", "POST", f"/v1/tasks/{task}/block", json=body)
        assert r.status_code == 200, r.text
    items = await hub.db.fetchall("SELECT seq FROM attention_items")
    assert len(items) >= 2
    await put(hub, "UPDATE attention_items SET state='new', judged_at=NULL, pushed_at=NULL")
    for i in items:
        assert await attention.judge(hub.db, i["seq"], night) is False
    await stage(team, tasks[0], "canceled", who="lead", note="not needed")
    assert (await attention.queued_due(hub.db, morning)) != []
    await team.call("e1", "POST", f"/v1/tasks/{tasks[1]}/unblock", json={"note": "found it"})
    assert await attention.release(hub.db, morning) is False  # nothing is left to ring for
    assert await attention.pushes_today(hub.db, morning) == 0


async def test_a_request_held_for_the_usage_window_is_not_released_for_a_finished_card(hub, repo):
    team = await setup(hub, repo)
    tasks = [await card(hub, team, f"Card {n}", "backlog") for n in range(2)]
    for task in tasks:
        await put(
            hub,
            "INSERT INTO quota_holds(agent_id, seq, message_id, sender_id, release_at, created_at)"
            " SELECT ?, seq, id, sender_id, '2026-01-01T00:00:00.000Z', 'x' FROM messages WHERE id=?",
            E1, task,
        )  # fmt: skip
    await clean(hub)
    await stage(team, tasks[0], "canceled", who="lead", note="not needed")
    assert await quota.release(hub.db, hub.app.state.notifier) == 2
    (told,) = [m for m in await read(hub, E1) if "were held" in m]
    assert tasks[1] in told and tasks[0] not in told
    assert await quota.release(hub.db, hub.app.state.notifier) == 0


async def test_the_wake_ladder_stops_for_a_finished_card(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Asked", "in_progress")
    await stage(team, task, "review", reviewer=E2)
    m = await hub.db.fetchone("SELECT seq, sender_id, created_at FROM messages WHERE json_extract(data,'$.kind')='task_review'")  # fmt: skip
    await put(
        hub,
        "INSERT INTO ladder_items(seq, agent_id, sender_id, created_at, rung, fired, due_at) VALUES (?,?,?,?,4,'',?)",
        m["seq"], E2, m["sender_id"], m["created_at"], m["created_at"],
    )  # fmt: skip
    over = f"SELECT ({ladder._OVER}) AS o FROM ladder_items"
    assert (await hub.db.fetchone(over))["o"] == 0
    await stage(team, task, "complete", who="lead")
    assert (await hub.db.fetchone(over))["o"] == 1


# ------------------------------------------------------------------------------------------------ who else reads the board's lists
async def test_a_chase_is_not_sent_for_a_card_finished_since_git_was_read(hub, repo, monkeypatch):
    monkeypatch.setattr(derive, "ON", True)
    team = await setup(hub, repo)
    task = await card(hub, team, "Close call", "in_progress")
    await stage(team, task, "review", reviewer=E2)
    (seen,) = await derive._cards(hub.db, ("review",))
    await stage(team, task, "complete", who="lead")

    async def as_read(db, states, task_id=None):
        return [seen]

    async def held(db, card, watched):
        return derive.Move(card, "review", "deployed abcdef12, waiting for its reviewer (r)")

    monkeypatch.setattr(derive, "_cards", as_read)
    monkeypatch.setattr(derive, "derive", held)
    await clean(hub)
    assert await derive.chase_reviewers(hub.db, None, {}) == []
    assert await rung(hub, E2) == 0


async def test_the_session_start_block_and_the_digest_leave_out_what_was_finished_since(hub, repo):
    team = await setup(hub, repo)
    a = await card(hub, team, "A", "in_progress")
    b = await card(hub, team, "B", "in_progress")
    listed = [{"id": k, "team": "kg2", "agent": E1, "since": "x"} for k in (a, b)]
    snap = {"at": "x", "unlinked": [], "unlinked_n": 0, "loose": [], "stale": listed, "landed": [], "deliverables": [], "moved": [], "heads": {}}  # fmt: skip
    async with hub.db.write() as c:
        await truth._put(c, truth.STATE_KEY, snap)
    assert "2 stale cards" in await truth.digest_line(hub.db, "")
    await stage(team, a, "backlog", note="not now")
    await stage(team, b, "review")
    await stage(team, b, "complete", who="lead")
    assert "0 stale cards" in await truth.digest_line(hub.db, "")
    assert "no update for a day" not in (await discipline.brief(hub.db, E1))["text"]


async def test_a_session_start_asks_for_no_verdict_in_an_archived_team(hub, repo):
    team = await setup(hub, repo)
    task = await card(hub, team, "Asked", "in_progress")
    await stage(team, task, "review", reviewer=E2)
    assert task in (await discipline.brief(hub.db, E2))["text"]
    await put(hub, "UPDATE teams SET status='archived'")
    assert task not in (await discipline.brief(hub.db, E2))["text"]


async def test_the_daily_checks_still_reach_a_card_that_needs_them(hub, repo):
    """The control: with the look at the moment of storing, every sweep still tells what it found."""
    team = await setup(hub, repo)
    working = await card(hub, team, "Forgotten", "in_progress")
    waiting = await card(hub, team, "Unanswered", "in_progress")
    await stage(team, waiting, "review", reviewer=E2)
    gone = await card(hub, team, "Unheld", "in_progress")
    await stage(team, gone, "review")
    await put(hub, "UPDATE tasks SET assignee_id=NULL WHERE message_id=?", gone)
    old = await card(hub, team, "Old idea", "backlog")
    told = await forgotten.sweep(hub.db, None, datetime.now(UTC) + timedelta(hours=30))
    assert {working, waiting, gone, old} <= set(told)
    assert all(not m.startswith("[hub:") for m in await read(hub, LEAD))
    assert await state_of(hub, working) == "working"


@pytest.mark.parametrize("status", ["active", "done"])
async def test_ayman_hears_of_no_unacknowledged_directive_that_is_over(hub, repo, status):
    """Held for the quiet hours, the line about it went out in the morning whatever had become of the directive."""
    from hub.teams import delivery

    team = await setup(hub, repo)
    r = await team.call("owner", "POST", "/v1/directives", json={
        "title": "Ship it", "definition_of_done": "live", "assign": {"team_id": "kg2"},
    })  # fmt: skip
    assert r.status_code < 300, r.text
    goal = r.json()["id"]
    await put(hub, "DELETE FROM goal_deliveries")
    await put(
        hub,
        "INSERT INTO goal_deliveries(goal_id, version, agent_id, team_id, role, event, sender, body, pull_only, created_at, message_id,"
        " escalated_at) VALUES (?,1,?,'kg2','holder','new','system','b',0,'x','m','x')",
        goal, LEAD,
    )  # fmt: skip
    await put(hub, "UPDATE goals SET status=? WHERE id=?", status, goal)
    await delivery._ping(hub.db, hub.app.state, datetime(2026, 11, 26, 18, 0, tzinfo=UTC))
    told = await hub.db.fetchall("SELECT 1 FROM messages WHERE body LIKE '%has not acknowledged%'")
    assert len(told) == (1 if status == "active" else 0)


async def test_a_review_asked_before_the_hand_in_says_that_its_time_is_not_come(hub, repo):
    """`--review` on a card that is not handed in yet names its reviewer: nothing "ended", and the hand-in makes the request ring."""
    team = await setup(hub, repo)
    task = await card(hub, team, "Later", "backlog")
    await clean(hub)
    r = await team.call("lead", "POST", "/v1/pipeline/dispatch", json={"to": E2, "card_id": task, "review": True})  # fmt: skip
    assert r.status_code == 200, r.text
    (early,) = [m for m in await read(hub, E2) if "Later" in m]
    assert f"card {task} does not wait for this now]" in early and await rung(hub, E2) == 0
    for to in ("in_progress", "review"):
        assert (await stage(team, task, to)).status_code == 200
    assert await rung(hub, E2) == 1
    assert not any(m.startswith("[hub:") for m in await read(hub, E2))
