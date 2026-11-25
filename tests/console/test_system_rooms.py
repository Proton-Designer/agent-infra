"""TASK-186: system rooms are signal, not noise. No join/leave posts, no auto-join for temporary sessions, automatic posts never unread,
#ops = alerts, the hidden #selftest room, #announcements and #work-queue archived, and the one-off dead-member cleanup."""

from __future__ import annotations

import pytest

from hub.agents import service
from hub.auth import scopes as sc
from hub.console import channels, rooms_view
from hub.console import service as console_service
from hub.console.home import system_panel
from hub.db import migrate as mig
from hub.delivery.reaper import reap_once
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio

PAST = "2020-01-01T00:00:00.000Z"


async def rooms_of(hub, agent_id):
    rows = await hub.db.fetchall(
        "SELECT r.name FROM members m JOIN rooms r ON r.id=m.room_id WHERE m.agent_id=?",
        (agent_id,),
    )
    return {r["name"] for r in rows}


async def session(hub):
    return await service.spawn_session(
        hub.db, "ayman", frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )


# ---- 1. no join/leave notices; one #ops line for an unexpected revocation of a permanent agent
async def test_an_expired_session_leaves_no_notice_in_any_room(hub):
    s = await session(hub)
    await add_message(hub, "ayman", room="room-general", body="real")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at=? WHERE id=?", (PAST, s.id))
    assert await reap_once(hub.db, hub.app.state.notifier) == [s.id]
    assert await hub.db.fetchall("SELECT 1 FROM messages WHERE kind='system'") == []
    assert await hub.db.fetchone(
        "SELECT 1 FROM audit_log WHERE action='agent.expire' AND target=?", (s.id,)
    )


async def test_revoking_a_permanent_agent_by_the_owner_is_silent_but_by_anything_else_is_one_ops_line(
    hub,
):
    await hub.make("p1")
    await hub.make("p2")
    await service.revoke(hub.db, "ayman", "p1")
    assert await hub.db.fetchall("SELECT 1 FROM messages WHERE room_id='room-ops'") == []
    await service.revoke(hub.db, "oauth-client", "p2")
    rows = await hub.db.fetchall("SELECT sender_id, body FROM messages WHERE room_id='room-ops'")
    assert [(r["sender_id"], r["body"]) for r in rows] == [
        ("system", "permanent agent p2 was revoked by oauth-client")
    ]
    assert await hub.db.fetchall("SELECT 1 FROM messages WHERE room_id <> 'room-ops'") == []


async def test_revoking_a_temporary_session_posts_nothing(hub):
    s = await session(hub)
    await service.revoke(hub.db, "oauth-client", s.id)
    assert await hub.db.fetchall("SELECT 1 FROM messages") == []


# ---- 2. temporary sessions do not auto-join; permanent agents do (but never the hidden room)
async def test_sessions_and_children_do_not_join_system_rooms_permanent_agents_do(hub):
    s = await session(hub)
    kid = await service.create_child(hub.db, s.id, "kid", None)
    assert await rooms_of(hub, s.id) == set() and await rooms_of(hub, kid.id) == set()
    await hub.make("perm")
    got = await rooms_of(hub, "perm")
    assert {"#general", "#ops", "#brain-updates", "#brain-inbox"} <= got
    assert not ({"#selftest", "#work-queue", "#announcements"} & got)


async def test_the_migration_cleanup_removes_dead_memberships_everywhere_but_dms_and_is_idempotent(
    hub,
):
    await hub.make("gone")
    await hub.make("alive")
    await hub.make("exp")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET revoked_at=? WHERE id='gone'", (PAST,))
        await c.execute("UPDATE agents SET expires_at=? WHERE id='exp'", (PAST,))
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy)"
            " VALUES ('dm:alive:gone', NULL, 'dm', 'alive', ?, 'all', 'admins')",
            (PAST,),
        )
        for a in ("alive", "gone"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at) VALUES ('dm:alive:gone', ?, 'member', ?)",
                (a, PAST),
            )
    await add_message(hub, "alive", room="room-general", body="kept")
    before = len(await hub.db.fetchall("SELECT 1 FROM messages"))
    sql = next(p for v, p in mig._migration_files() if v == 22).read_text()
    for _ in range(2):  # idempotent
        async with hub.db.write() as c:
            await c.executescript(sql)
    names = {
        r["name"]
        for r in await hub.db.fetchall(
            "SELECT r.name FROM members m JOIN rooms r ON r.id=m.room_id WHERE m.agent_id IN ('gone','exp') AND r.kind<>'dm'"
        )
    }
    assert names == set()
    assert await hub.db.fetchone(
        "SELECT 1 FROM members WHERE room_id='dm:alive:gone' AND agent_id='gone'"
    )  # the DM keeps the row
    assert "#general" in await rooms_of(hub, "alive")
    assert len(await hub.db.fetchall("SELECT 1 FROM messages")) == before  # no message touched


# ---- 3. automatic posts are never unread
async def test_system_and_selftest_posts_never_count_as_unread_but_real_ones_do(hub):
    await hub.make("selftest")
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute("UPDATE members SET last_read_seq=0 WHERE agent_id='ayman'")
    await add_message(hub, "system", room="room-ops", body="alert", kind="system")
    await add_message(
        hub, "selftest", room="room-ops", body="selftest 2026-11-25 04:30 UTC: PASS (4/4)"
    )
    view = await rooms_view.build(hub.db, "ayman")
    assert view["unread"] == 0
    rl = {r["id"]: r["unread"] for r in await channels.rooms_list(hub.db, "ayman")}
    assert rl["room-ops"] == 0
    await add_message(hub, "w1", room="room-general", body="a real message")
    view = await rooms_view.build(hub.db, "ayman")
    assert view["unread"] == 1
    rl = {r["id"]: r["unread"] for r in await channels.rooms_list(hub.db, "ayman")}
    assert rl["room-general"] == 1 and rl["room-ops"] == 0


async def test_system_dms_to_the_owner_do_not_light_the_sidebar_badge_or_home(hub):
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy)"
            " VALUES ('dm:ayman:system', NULL, 'dm', 'system', ?, 'all', 'admins')",
            (PAST,),
        )
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy)"
            " VALUES ('dm:ayman:w1', NULL, 'dm', 'w1', ?, 'all', 'admins')",
            (PAST,),
        )
        for r, a in (("dm:ayman:system", "ayman"), ("dm:ayman:w1", "ayman")):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, last_read_seq) VALUES (?,?, 'member', ?, 0)",
                (r, a, PAST),
            )
    await add_message(hub, "system", room="dm:ayman:system", body="[forwarded]")
    assert (await console_service.unread_dms(hub.db, "ayman"))["total"] == 0
    await add_message(hub, "w1", room="dm:ayman:w1", body="hello")
    assert (await console_service.unread_dms(hub.db, "ayman"))["total"] == 1


# ---- 4. a selftest FAIL is on Home under "Needs a look" with a link
async def test_a_failing_selftest_is_a_needs_a_look_line_with_a_link(hub):
    items = [
        {
            "key": "selftest",
            "label": "selftest",
            "state": console_service.WARN,
            "text": "FAIL (3/4) 1 h",
        }
    ]
    panel = await system_panel(hub.db, hub.app.state, items)
    p = [x for x in panel["problems"] if x["key"] == "selftest"]
    assert p and p[0]["text"] == "the nightly self-check is failing" and p[0]["href"]


# ---- 5. the hidden #selftest room
async def test_selftest_room_exists_hidden_and_is_joined_by_the_selftest_service_only(hub):
    room = await hub.db.fetchone(
        "SELECT id, console_state, archived_at FROM rooms WHERE name='#selftest'"
    )
    assert (
        room["console_state"] == "archived" and room["archived_at"] is None
    )  # filed away in the console, still postable
    await hub.make("selftest")
    await hub.make("someone")
    assert "#selftest" in await rooms_of(hub, "selftest")
    assert "#selftest" not in await rooms_of(hub, "someone")
    view = await rooms_view.build(hub.db, "ayman")
    where = {r["label"]: s["key"] for s in view["sections"] for r in s["rows"]}
    assert where["#selftest"] == "archive"


# ---- 6. #announcements and #work-queue are archived: nothing is deleted, nothing can post
async def test_announcements_and_work_queue_are_archived_and_refuse_posts(hub):
    rows = {
        r["name"]: r["archived_at"]
        for r in await hub.db.fetchall("SELECT name, archived_at FROM rooms")
    }
    assert (
        rows["#announcements"] and rows["#work-queue"] and not rows["#ops"] and not rows["#general"]
    )
    tok = await hub.make("w1")
    r = await hub.client.post(
        "/v1/rooms/room-work-queue/messages", headers=hub.h(tok), json={"body": "x"}
    )
    assert r.status_code >= 400
    assert await hub.db.fetchone(
        "SELECT 1 FROM rooms WHERE id='room-work-queue'"
    )  # still there, reversible
    view = await rooms_view.build(hub.db, "ayman")
    labels = {r["label"] for s in view["sections"] for r in s["rows"]}
    assert "#work-queue" not in labels and "#announcements" not in labels
