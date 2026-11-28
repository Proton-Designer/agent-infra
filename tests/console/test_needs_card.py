"""NEEDS-YOU: what becomes a row, how rows are grouped and snoozed, and that each button moves the right task as the owner."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from hub.console import home, needs_card
from hub.db.util import new_id, now
from hub.delivery.inbox import fetch_inbox
from tests.console.test_calm import dm
from tests.console.test_console import HX, client, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio
ACT = "/dashboard/home/needs/act"


async def setup(hub):
    for agent in ("eng-a", "lead-a", "solo"):
        await hub.make(agent)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy)"
            " VALUES ('room-tm','team-tm','group','system','t','all','admins')"
        )
        for agent in ("ayman", "eng-a", "lead-a"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, joined_at, notify) VALUES ('room-tm',?,'t','all')",
                (agent,),
            )
        await c.execute(
            "INSERT INTO teams(id, name, host, status, color, room_id, lead_agent_id, created_at, updated_at)"
            " VALUES ('tm','Tracker','mini','running','teal','room-tm','lead-a','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        for agent, role in (("lead-a", "Lead"), ("eng-a", "Engineer")):
            await c.execute(
                "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES ('tm',?,?,'sonnet','t')",
                (agent, role),
            )


async def card_task(
    hub,
    title,
    *,
    state="input_required",
    reason=None,
    poster="lead-a",
    who="eng-a",
    team: str | None = "tm",
    spec="",
):
    mid, _ = await add_message(
        hub, poster, room="room-tm" if team else "room-general", body=title, kind="task", task=True
    )
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET data=? WHERE id=?",
            (json.dumps({"task": {"title": title, "spec": spec}}), mid),
        )
        await c.execute(
            "UPDATE tasks SET state=?, assignee_id=?, team_id=?, title=?, updated_at=? WHERE message_id=?",
            (state, who, team, title, now(), mid),
        )
        if reason is not None:
            await c.execute(
                "INSERT INTO task_blockers(id, task_id, on_kind, on_id, reason, created_by, created_at) VALUES (?,?,'owner','ayman',?,?,?)",
                (new_id(), mid, reason, who, now()),
            )
    return mid


async def rows(hub):
    return {
        r["title"]: r
        for r in (await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC)))["rows"]
    }


async def state_of(hub, mid):
    r = await hub.db.fetchone("SELECT state FROM tasks WHERE message_id=?", (mid,))
    assert r is not None
    return r["state"]


async def test_each_kind_of_waiting_task_is_a_row_and_nothing_else_is(hub):
    await setup(hub)
    await card_task(hub, "Create the check", reason="sign up at the site")
    await card_task(hub, "Which name?", reason="Which sender name should it use?")
    await card_task(
        hub,
        "Phase 0",
        reason="needs three things",
        spec="1. Xcode installed?\n2. Team id\n3) Test number",
    )
    await card_task(hub, "Review my package", state="review", poster="ayman")
    await card_task(hub, "Someone else's review", state="review", poster="lead-a")
    blocked_on_agent = await card_task(hub, "Waiting on the lead", reason="x")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE task_blockers SET on_kind='agent', on_id='lead-a' WHERE task_id=?",
            (blocked_on_agent,),
        )
    got = await rows(hub)
    assert {t: r["kind"] for t, r in got.items()} == {
        "Create the check": "do", "Which name?": "answer", "Phase 0": "answer", "Review my package": "review",
    }  # fmt: skip
    assert got["Phase 0"]["asks"] == ["Xcode installed?", "Team id", "Test number"]
    assert (
        got["Create the check"]["why"] == "sign up at the site"
        and got["Create the check"]["team"]["color"] == "teal"
    )


async def test_rows_group_by_team_with_other_last_and_messages_and_chores_are_folded_in(hub):
    await setup(hub)
    await card_task(hub, "Team card", reason="please")
    await card_task(hub, "Loose card", reason="please", team=None, who="solo", poster="solo")
    await dm(hub, "solo", 2, make=False)
    await add_message(hub, "system", room="room-ops", kind="system", body="the disk is nearly full")
    d = await needs_card.build(hub.db, hub.app.state, "ayman", datetime.now(UTC))
    assert [g["name"] for g in d["groups"]] == ["Tracker", "Other"]
    assert d["count"] == 3 and d["system"] == 1  # the notice is only counted
    assert await home.needs_count(hub.db, hub.app.state, "ayman") == 3  # badge, tile and card agree
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/home")).text
    assert 'class="hm-tn">3<' in html and html.count('name="ny"') == 3
    sysn = d["system"] + len(
        (await home.svc.status_bar(hub.db, hub.app.state, "ayman"))["system"]["problems"]
    )
    assert f"{sysn} system items need a look" in html  # hub health and the notice share one line


async def test_snooze_hides_a_task_row_until_its_time(hub):
    await setup(hub)
    mid = await card_task(hub, "Later", reason="please")
    c = await login(hub)
    for until in ("1h", "tonight", "morning", "nextweek"):
        r = await c.post(
            "/dashboard/home/snooze", data={"key": f"task:{mid}", "until": until}, headers=HX
        )
        assert r.status_code == 200 and "1 snoozed" in r.text and "Later" not in r.text, until
    monday = home._until("nextweek", datetime(2026, 11, 28, 15, tzinfo=UTC), home.ZoneInfo("UTC"))
    assert (monday.weekday(), monday.hour, monday.day) == (0, 9, 30)


async def test_each_button_moves_the_right_task_and_speaks_as_the_owner(hub):
    await setup(hub)
    ok = await card_task(hub, "Approve me", state="review", poster="ayman")
    back = await card_task(hub, "Change me", state="review", poster="ayman")
    ask = await card_task(hub, "Answer me", reason="need two things", spec="1. Xcode?\n2. Team id?")
    chore = await card_task(hub, "Do me", reason="sign up")
    other = await card_task(hub, "Leave me", reason="not touched")
    c = await login(hub)

    async def press(task, action, **form):
        return await c.post(
            ACT, data={"task_id": task, "action": action, "from": "eng-a", **form}, headers=HX
        )

    for task, action, form, state in (
        (ok, "approve", {}, "completed"),
        (back, "changes", {"note": "rename it"}, "working"),
        (ask, "answer", {"a1": "yes", "a2": "ABC123", "note": "go"}, "working"),
        (chore, "done", {}, "working"),
    ):
        r = await press(task, action, **form)
        assert r.status_code == 200 and "Sent to Tracker engineer (eng-a) (Tracker)" in r.text, (
            action,
            r.text[:300],
        )
        assert await state_of(hub, task) == state, action
    assert await state_of(hub, other) == "input_required"
    heard = {
        m["thread_root"]: m
        for m in await fetch_inbox(
            hub.db, "eng-a", since=0, room=None, mentions_only=True, limit=50
        )
        if m["kind"] == "task_update"
    }
    assert all(
        m["from"]["id"] == "ayman" and m["trust"] == "owner_verified" for m in heard.values()
    )
    assert heard[ask]["content"] == "task working: 1. Xcode? yes\n2. Team id? ABC123\ngo"
    assert heard[chore]["content"] == "task working: done by Ayman"
    assert (
        await hub.db.fetchone("SELECT COUNT(*) n FROM task_blockers WHERE resolved_at IS NULL")
    )["n"] == 1


async def test_actions_need_the_owner_session_csrf_and_a_card_that_still_waits(hub):
    await setup(hub)
    mid = await card_task(hub, "Guarded", reason="sign up")
    body = {"task_id": mid, "action": "done"}
    assert (await client(hub.app).post(ACT, data=body, headers=HX)).status_code == 401
    c = await login(hub)
    assert (await c.post(ACT, data=body)).status_code == 403  # no HX-Request
    assert (
        await c.post(ACT, data=body, headers={**HX, "origin": "http://evil.example"})
    ).status_code == 403
    for action in ("approve", "answer", "nonsense"):  # not this card's buttons
        r = await c.post(ACT, data={**body, "action": action}, headers=HX)
        assert r.status_code == 200 and "Not done:" in r.text, action
    assert await state_of(hub, mid) == "input_required"
    assert "Not done:" in (await c.post(ACT, data={**body, "task_id": "01NOPE"}, headers=HX)).text
    assert "Sent to" in (await c.post(ACT, data=body, headers=HX)).text
    assert "no longer waits" in (await c.post(ACT, data=body, headers=HX)).text


async def test_peer_text_is_escaped_and_a_plain_task_can_be_answered(hub):
    await setup(hub)
    mid = await card_task(
        hub,
        "<img src=x onerror=1>",
        reason="<script>x</script>?",
        team=None,
        who="solo",
        poster="solo",
    )
    async with hub.db.write() as c:
        await c.execute("INSERT INTO members(room_id, agent_id, joined_at) SELECT 'room-general','ayman','t'"
                        " WHERE NOT EXISTS (SELECT 1 FROM members WHERE room_id='room-general' AND agent_id='ayman')")  # fmt: skip
    c = await login(hub)
    html = (await c.get("/dashboard/fragments/home")).text
    assert "<script>x" not in html and "<img src=x" not in html and "&lt;script&gt;" in html
    r = await c.post(ACT, data={"task_id": mid, "action": "answer", "note": "fine"}, headers=HX)
    assert "Sent to" in r.text and await state_of(hub, mid) == "working"
