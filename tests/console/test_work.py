"""Work page (TASK-046): goals + a kanban per goal, filters, create goal/task, link, assign, owner-only, audited."""

from __future__ import annotations

import pytest

from hub.goals import service as goals
from tests.console.test_channels import FakeBridge  # noqa: F401
from tests.console.test_console import HX, _owner_ctx, client, ct_of, fake_probe, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


async def seed(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    owner = await _owner_ctx(hub)
    g1 = await goals.create_goal(hub.db, owner, "Ship v1", why="because")
    g2 = await goals.create_goal(hub.db, owner, "Spring admin")
    t1, _ = await add_message(hub, "w1", body="a", kind="task", task=True)
    t2, _ = await add_message(hub, "w1", body="b <i>x</i>‮", kind="task", task=True)
    t3, _ = await add_message(hub, "w1", body="loose", kind="task", task=True)
    await goals.link_task(hub.db, owner, t1, g1["id"])
    await goals.link_task(hub.db, owner, t2, g1["id"])
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tasks SET state='completed', assignee_id='w1' WHERE message_id=?", (t1,)
        )
        await c.execute(
            "UPDATE tasks SET state='working', assignee_id='w1' WHERE message_id=?", (t2,)
        )
    return owner, g1, g2, (t1, t2, t3)


async def test_work_page_shows_goals_kanban_progress_and_unfiled(hub):
    owner, g1, g2, (t1, t2, t3) = await seed(hub)
    c = await login(hub)
    r = await c.get("/dashboard/work/board")
    html = r.text
    assert (
        r.status_code == 200 and "Ship v1" in html and "Spring admin" in html and "because" in html
    )
    assert '<progress class="goal-bar" value="1" max="2"' in html and 'style="' not in html
    ship = html.split('data-goal="' + g1["id"] + '"')[1].split("</section>")[0]
    assert (
        'data-state="working"' in ship
        and "b &lt;i&gt;x&lt;/i&gt;[hidden U+202E]" in ship
        and "‮" not in html
    )
    unfiled = html.split('data-goal="none"')[1]
    assert "Unfiled" in html and "loose" in unfiled
    assert 'draggable="true"' in unfiled  # a submitted task can be dragged to an idle agent
    assert (await c.get("/dashboard/fragments/work")).status_code == 200


async def test_filters_by_goal_agent_state_device_and_status(hub):
    owner, g1, g2, (t1, t2, t3) = await seed(hub)
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine='mini' WHERE id='w1'")
        await c.execute("UPDATE goals SET status='done' WHERE id=?", (g2["id"],))
    c = await login(hub)
    only = (await c.get(f"/dashboard/work/board?goal={g1['id']}")).text
    board = only.split('id="work"')[1]
    assert "Ship v1" in board and "Spring admin" not in board and "loose" not in board
    assert "loose" in (await c.get("/dashboard/work/board?goal=none")).text.split('id="work"')[1]
    assert (
        "Spring admin" not in (await c.get("/dashboard/work/board")).text.split('id="work"')[1]
    )  # done goals hidden by default
    assert (
        "Spring admin" in (await c.get("/dashboard/work/board?show=all")).text.split('id="work"')[1]
    )
    by_state = (await c.get("/dashboard/work/board?state=working")).text.split('id="work"')[1]
    assert "b &lt;i&gt;" in by_state and "loose" not in by_state
    assert (
        "b &lt;i&gt;"
        in (await c.get("/dashboard/work/board?agent=w1&device=mini")).text.split('id="work"')[1]
    )
    assert (
        "b &lt;i&gt;"
        not in (await c.get("/dashboard/work/board?device=macbook")).text.split('id="work"')[1]
    )


async def test_create_goal_validation_and_audit(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    assert (await c.post("/dashboard/work/goals", data={"title": "G"})).status_code == 403  # CSRF
    r = await c.post(
        "/dashboard/work/goals",
        data={"title": "New <b>goal</b>", "why": "w", "target_date": "2027-03-01"},
        headers=HX,
    )
    assert "goal created" in r.text and "New &lt;b&gt;goal&lt;/b&gt;" in r.text
    r = await c.post(
        "/dashboard/work/goals", data={"title": "bad", "target_date": "tomorrow"}, headers=HX
    )
    assert "not done" in r.text and "422" in r.text
    assert "goal.create" in [
        x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")
    ]


async def test_goal_status_changes_need_server_side_confirmation_for_done_and_dropped(hub):
    owner, g1, g2, _ = await seed(hub)
    c = await login(hub)
    r = await c.post(
        f"/dashboard/work/goals/{g1['id']}/status", data={"status": "dropped"}, headers=HX
    )
    assert (
        "Mark goal <b>Ship v1</b> as <b>dropped</b>?" in r.text
        and 'name="confirm" value="yes"' in r.text
    )
    ct = ct_of(r.text)
    assert (await hub.db.fetchone("SELECT status FROM goals WHERE id=?", (g1["id"],)))[
        "status"
    ] == "active"
    r = await c.post(
        f"/dashboard/work/goals/{g1['id']}/status", data={"status": "paused"}, headers=HX
    )
    assert "goal paused" in r.text
    r = await c.post(
        f"/dashboard/work/goals/{g1['id']}/status",
        data={"status": "dropped", "confirm": "yes", "ct": ct},
        headers=HX,
    )
    assert (await hub.db.fetchone("SELECT status FROM goals WHERE id=?", (g1["id"],)))[
        "status"
    ] == "dropped"
    r = await c.post(
        f"/dashboard/work/goals/{g1['id']}/status", data={"status": "bogus"}, headers=HX
    )
    assert "not done" in r.text and "422" in r.text


async def test_create_task_links_to_a_goal_and_a_missing_goal_posts_nothing(hub):
    owner, g1, g2, _ = await seed(hub)
    c = await login(hub)
    r = await c.post(
        "/dashboard/work/tasks",
        data={
            "room": "room-general",
            "title": "Book dentist",
            "spec": "call them",
            "goal_id": g1["id"],
        },
        headers=HX,
    )
    assert "task created" in r.text
    t = await hub.db.fetchone(
        "SELECT t.goal_id, t.state, m.sender_id, m.kind FROM tasks t JOIN messages m ON m.id=t.message_id WHERE m.body LIKE 'Book dentist%'"
    )
    assert (t["goal_id"], t["state"], t["sender_id"], t["kind"]) == (
        g1["id"],
        "submitted",
        "ayman",
        "task",
    )
    acts = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "console.task" in acts and "goal.link_task" in acts
    before = (await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages"))["n"]
    r = await c.post(
        "/dashboard/work/tasks",
        data={"room": "room-general", "title": "x", "spec": "y", "goal_id": "01NOSUCHGOAL"},
        headers=HX,
    )
    assert "not done" in r.text and "404" in r.text
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages"))["n"] == before


async def test_move_and_unfile_a_task(hub):
    owner, g1, g2, (t1, t2, t3) = await seed(hub)
    c = await login(hub)
    r = await c.post(f"/dashboard/work/tasks/{t3}/goal", data={"goal_id": g2["id"]}, headers=HX)
    assert "task moved" in r.text
    assert (await hub.db.fetchone("SELECT goal_id FROM tasks WHERE message_id=?", (t3,)))[
        "goal_id"
    ] == g2["id"]
    r = await c.post(f"/dashboard/work/tasks/{t3}/goal", data={"goal_id": ""}, headers=HX)
    assert "task unfiled" in r.text
    assert (await hub.db.fetchone("SELECT goal_id FROM tasks WHERE message_id=?", (t3,)))[
        "goal_id"
    ] is None
    r = await c.post("/dashboard/work/tasks/01NOSUCH/goal", data={"goal_id": g1["id"]}, headers=HX)
    assert "not done" in r.text and "404" in r.text


async def test_assign_uses_the_existing_dashboard_rules(hub):
    owner, g1, g2, (t1, t2, t3) = await seed(hub)
    await hub.make("w2")
    c = await login(hub)
    r = await c.post(f"/dashboard/work/tasks/{t3}/assign", data={"agent_id": "w2"}, headers=HX)
    assert "not done" in r.text and "409" in r.text  # w2 is not idle (no presence)
    async with hub.db.write() as cx:
        await cx.execute(
            "INSERT INTO presence(agent_id, status, heartbeat_at, connected) VALUES ('w2','idle', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 1) ON CONFLICT(agent_id) DO UPDATE SET status='idle', heartbeat_at=excluded.heartbeat_at, connected=1"
        )
        await cx.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify) VALUES ('room-general','w2','member','2026-01-01T00:00:00.000Z','mentions')"
        )
    r = await c.post(f"/dashboard/work/tasks/{t3}/assign", data={"agent_id": "w2"}, headers=HX)
    assert "assigned to w2" in r.text
    assert "dashboard.assign" in [
        x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")
    ]
    dm = await hub.db.fetchone("SELECT body FROM messages WHERE data LIKE '%assigned_task%'")
    assert t3 in dm["body"] and "loose" not in dm["body"]  # the DM never carries task text


async def test_every_work_route_is_owner_only_and_csrf_protected(hub):
    tok = await hub.make("w1")
    anon, other = client(hub.app), client(hub.app, cookies={"hub_session": tok})
    gets = ["/dashboard/fragments/work"]
    posts = [
        "/dashboard/work/goals",
        "/dashboard/work/goals/x/status",
        "/dashboard/work/tasks",
        "/dashboard/work/tasks/x/goal",
        "/dashboard/work/tasks/x/assign",
    ]
    form = {"title": "t", "spec": "s", "room": "room-general", "status": "paused", "agent_id": "w1"}
    assert (await anon.get("/dashboard/work/board")).status_code == 303
    assert (await other.get("/dashboard/work/board")).status_code == 403
    for p in gets:
        assert (await anon.get(p)).status_code == 401 and (await other.get(p)).status_code == 403, p
    for p in posts:
        assert (await anon.post(p, data=form, headers=HX)).status_code == 401, p
        assert (await other.post(p, data=form, headers=HX)).status_code == 403, p
    owner = await login(hub)
    for p in posts:
        assert (await owner.post(p, data=form)).status_code == 403, p  # no HX-Request header
        r = await owner.post(p, data=form, headers={**HX, "Origin": "http://evil.example"})
        assert r.status_code == 403, p


async def test_the_status_form_itself_never_carries_confirm_yes(hub):
    owner, g1, g2, _ = await seed(hub)
    c = await login(hub)
    page = (await c.get("/dashboard/work/board")).text.split('id="work"')[
        1
    ]  # the board only (the status bar has its own pause confirm)
    assert (
        'name="confirm"' not in page and "hx-confirm" not in page
    )  # a real server-rendered step, not a constant
    r = await c.post(
        f"/dashboard/work/goals/{g1['id']}/status", data={"status": "done"}, headers=HX
    )
    assert r.text.count('name="confirm" value="yes"') == 1 and "Yes, mark done" in r.text
    assert (await hub.db.fetchone("SELECT status FROM goals WHERE id=?", (g1["id"],)))[
        "status"
    ] == "active"


async def test_work_page_escapes_and_reveals_hidden_characters_everywhere(hub):
    hub.app.state.console_probe = fake_probe()
    owner, g1, g2, (t1, t2, t3) = await seed(hub)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE goals SET title=?, why=? WHERE id=?",
            ("<script>alert(1)</script> G\u202e", "why\u200b<img src=x onerror=boom()>", g2["id"]),
        )
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES ('room-x','#r\u202eoom','channel','ayman','2026-01-01T00:00:00.000Z','all','admins')"
        )
        await c.execute(
            "INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES ('room-x','ayman','owner','2026-01-01T00:00:00.000Z','all')"
        )
        await c.execute(
            "UPDATE messages SET data=? WHERE id=?",
            ('{"task":{"title":"<script>alert(2)</script>\u200bT"}}', t3),
        )
    c = await login(hub)
    for path in ("/dashboard/work/board", "/dashboard/fragments/work"):
        html = (await c.get(path)).text
        assert "<script>alert" not in html and "<img src=x" not in html, path
        assert "&lt;script&gt;alert(1)&lt;/script&gt; G[hidden U+202E]" in html, path
        assert (
            "why[hidden U+200B]&lt;img" in html
            and "&lt;script&gt;alert(2)&lt;/script&gt;[hidden U+200B]T" in html
        ), path
        assert "\u202e" not in html and "\u200b" not in html, path
    assert (
        "#r[hidden U+202E]oom" in (await c.get("/dashboard/work/board")).text
    )  # room names in the new-task select


async def test_create_task_checks_the_link_scope_before_posting_and_audits_partial_failures(hub):
    owner, g1, g2, _ = await seed(hub)
    c = await login(hub)
    before = (await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages"))["n"]
    async with hub.db.write() as cx:  # an owner token minted before hub:goals existed
        await cx.execute(
            "UPDATE agents SET scopes=? WHERE id='ayman'",
            ('["admin","hub:read","hub:send","hub:tasks","hub:rooms"]',),
        )
    r = await c.post(
        "/dashboard/work/tasks",
        data={"room": "room-general", "title": "t", "spec": "s", "goal_id": g1["id"]},
        headers=HX,
    )
    assert "not done" in r.text and "hub:goals" in r.text
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages"))[
        "n"
    ] == before  # nothing was posted
    r = await c.post(
        "/dashboard/work/tasks",
        data={"room": "room-general", "title": "plain", "spec": "s"},
        headers=HX,
    )
    assert "task created" in r.text  # no goal: no scope needed
    assert "console.task" in [
        x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")
    ]


async def test_system_and_human_agents_are_not_assign_targets(hub):
    await seed(hub)
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO presence(agent_id, status, heartbeat_at, connected) VALUES ('system','idle', strftime('%Y-%m-%dT%H:%M:%fZ','now'), 1)"
            " ON CONFLICT(agent_id) DO UPDATE SET status='idle', connected=1, heartbeat_at=excluded.heartbeat_at"
        )
    html = (await (await login(hub)).get("/dashboard/work/board")).text
    assert 'data-agent="system"' not in html


async def test_partial_success_flash_is_amber_not_green_and_the_poll_leaves_a_confirm_open(
    hub, monkeypatch
):
    from fastapi import HTTPException

    from hub.goals import service as goals_service

    owner, g1, g2, _ = await seed(hub)
    c = await login(hub)

    async def boom(*a, **k):
        raise HTTPException(409, detail="nope")

    monkeypatch.setattr(goals_service, "link_task", boom)
    r = await c.post(
        "/dashboard/work/tasks",
        data={"room": "room-general", "title": "t", "spec": "s", "goal_id": g1["id"]},
        headers=HX,
    )
    assert "NOT filed" in r.text and '<p class="warn" role="status">' in r.text
    r = await c.post(
        "/dashboard/work/tasks",
        data={"room": "room-general", "title": "plain2", "spec": "s"},
        headers=HX,
    )
    assert '<p class="ok" role="status">task created' in r.text
    # the board's poll script skips while a confirm panel is open, and phones collapse empty columns
    js = (await c.get("/dashboard/static/work.js")).text
    assert 'querySelector(".confirm")' in js
    css = (await c.get("/dashboard/static/console.css")).text
    assert ".col.empty p" in css and "p.warn" in css
    page = (await c.get("/dashboard/work/board")).text
    assert 'class="col empty"' in page  # the class the phone CSS collapses
