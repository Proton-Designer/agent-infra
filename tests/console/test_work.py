"""Work page (TASK-046): goals + a kanban per goal, filters, create goal/task, link, assign, owner-only, audited."""

from __future__ import annotations

import pytest

from hub.goals import service as goals
from tests.console.test_channels import FakeBridge  # noqa: F401
from tests.console.test_console import HX, _owner_ctx, client, fake_probe, login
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
    r = await c.get("/dashboard/work")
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
    only = (await c.get(f"/dashboard/work?goal={g1['id']}")).text
    board = only.split('id="work"')[1]
    assert "Ship v1" in board and "Spring admin" not in board and "loose" not in board
    assert "loose" in (await c.get("/dashboard/work?goal=none")).text.split('id="work"')[1]
    assert (
        "Spring admin" not in (await c.get("/dashboard/work")).text.split('id="work"')[1]
    )  # done goals hidden by default
    assert "Spring admin" in (await c.get("/dashboard/work?show=all")).text.split('id="work"')[1]
    by_state = (await c.get("/dashboard/work?state=working")).text.split('id="work"')[1]
    assert "b &lt;i&gt;" in by_state and "loose" not in by_state
    assert (
        "b &lt;i&gt;"
        in (await c.get("/dashboard/work?agent=w1&device=mini")).text.split('id="work"')[1]
    )
    assert (
        "b &lt;i&gt;"
        not in (await c.get("/dashboard/work?device=macbook")).text.split('id="work"')[1]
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
    assert "needs confirm=yes" in r.text
    assert (await hub.db.fetchone("SELECT status FROM goals WHERE id=?", (g1["id"],)))[
        "status"
    ] == "active"
    r = await c.post(
        f"/dashboard/work/goals/{g1['id']}/status", data={"status": "paused"}, headers=HX
    )
    assert "goal paused" in r.text
    r = await c.post(
        f"/dashboard/work/goals/{g1['id']}/status",
        data={"status": "dropped", "confirm": "yes"},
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
    assert (await anon.get("/dashboard/work")).status_code == 303
    assert (await other.get("/dashboard/work")).status_code == 403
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
