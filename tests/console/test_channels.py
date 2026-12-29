"""Channels page (TASK-047): rooms/DMs list, bridges panel, room detail, post-as-Ayman through the normal service."""

from __future__ import annotations

import pytest

from hub.rooms.service import dm_room_id
from tests.console.test_console import HX, client, fake_probe, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio


class FakeBridge:
    def __init__(self, st):
        self.st = st

    async def status(self):
        return self.st


async def test_rooms_list_shows_dms_unread_and_rate(hub):
    await hub.make("w1")
    await add_message(hub, "w1", body="hello <b>x</b>")
    room = dm_room_id("ayman", "w1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?, NULL, 'dm', 'ayman', '2026-01-01T00:00:00.000Z', 'all', 'admins')",
            (room,),
        )
        for a in ("ayman", "w1"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')",
                (room, a),
            )
    await add_message(hub, "w1", body="dm for you", room=room)
    c = await login(hub)
    html = (await c.get("/dashboard/channels")).text
    assert "#general" in html and '<b class="ctitle">w1</b>' in html
    assert f"/dashboard/channels/{room}" in html
    row = next(x for x in html.split('<li class="rl-row') if '<b class="ctitle">w1</b>' in x)
    assert '<span class="unread" title="unread">1</span>' in row  # one unread DM for ayman


async def test_bridge_panel_shows_status_but_only_whitelisted_fields(hub):
    hub.app.state.console_probe = fake_probe()
    hub.app.state.slack_bridge = FakeBridge({
        "kind": "slack", "channel": "D0CKYPZGWA2", "peer_configured": True, "last_in": None, "last_out": "2026-01-01T00:00:00.000Z",
        "queue_depth": 2, "failures_24h": 3, "send_failures": 1, "poll_failures": 0,
        "token": "xoxc-SECRET-TOKEN", "cookie": "xoxd-SECRET-COOKIE", "token_file": "/data/secrets/slack_session_token",
        "ring": {"enabled": True, "session": "expired", "last_ring": None, "rings_today": 4, "daily_cap": 48, "held": False, "token": "xoxd-SECRET"},
    })  # fmt: skip
    c = await login(hub)
    html = (await c.get("/dashboard/channels")).text
    assert (
        "Slack bridge" in html and "Spectre ring" in html and "expired" in html and "4 / 48" in html
    )
    assert 'class="chip bad"' in html and "D0CKYPZGWA2" in html
    for secret in ("xoxc-", "xoxd-", "SECRET", "/data/secrets"):
        assert secret not in html, secret
    assert "Email bridge" in html and "ntfy" in html
    frag = (await c.get("/dashboard/fragments/bridges")).text
    assert "Spectre ring" in frag and "SECRET" not in frag


async def test_a_broken_bridge_does_not_break_the_page(hub):
    class Boom:
        async def status(self):
            raise RuntimeError("secret detail xoxc-1")

    hub.app.state.slack_bridge = Boom()
    hub.app.state.console_probe = fake_probe()
    html = (await (await login(hub)).get("/dashboard/channels")).text
    assert "Slack bridge" in html and "xoxc-1" not in html


async def test_room_detail_members_feed_escaped_and_scoped_to_the_room(hub):
    await hub.make("w1")
    await add_message(hub, "w1", body="<script>alert(1)</script> in general")
    c = await login(hub)
    html = (await c.get("/dashboard/channels/room-general")).text
    assert 'data-room="room-general"' in html and "w1" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and "<script>alert(1)" not in html
    assert (await c.get("/dashboard/channels/nope")).status_code == 404
    # a live message is drawn with textContent only (os.js also puts whole pages of the hub in place, escaped by the server)
    js = (await c.get("/dashboard/static/os.js")).text
    drawn = js[js.index("function bubble(") : js.index("function startFeed(")]
    assert "textContent" in drawn and "innerHTML" not in drawn and "m.room_id !== room" in js


async def test_post_as_ayman_goes_through_the_normal_service(hub):
    c = await login(hub)
    assert (
        await c.post("/dashboard/channels/room-general/post", data={"body": "hi"})
    ).status_code == 403  # CSRF
    r = await c.post(
        "/dashboard/channels/room-general/post", data={"body": "hi from <i>console</i>"}, headers=HX
    )
    assert r.status_code == 200 and "sent" in r.text
    m = await hub.db.fetchone(
        "SELECT sender_id, body, hop FROM messages WHERE room_id='room-general' ORDER BY seq DESC LIMIT 1"
    )
    assert (m["sender_id"], m["body"]) == ("ayman", "hi from <i>console</i>")
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "message.send" in actions  # the same audited path as the REST API
    # refusals from the service are shown, never swallowed: empty body, and an unknown room
    r = await c.post("/dashboard/channels/room-general/post", data={"body": "   "}, headers=HX)
    assert "not sent" in r.text and "422" in r.text
    assert (
        await c.post("/dashboard/channels/nope/post", data={"body": "x"}, headers=HX)
    ).status_code == 404
    # the page shows the message escaped
    html = (await c.get("/dashboard/channels/room-general")).text
    assert "hi from &lt;i&gt;console&lt;/i&gt;" in html


async def test_posting_while_paused_still_works_for_the_owner_and_is_owner_only(hub):
    tok = await hub.make("w1")
    c = await login(hub)
    await c.post("/dashboard/pause", headers=HX)
    assert (
        "sent"
        in (
            await c.post(
                "/dashboard/channels/room-general/post", data={"body": "owner can"}, headers=HX
            )
        ).text
    )
    other = client(hub.app, cookies={"hub_session": tok})
    assert (
        await other.post("/dashboard/channels/room-general/post", data={"body": "x"}, headers=HX)
    ).status_code == 403
    assert (
        await client(hub.app).post(
            "/dashboard/channels/room-general/post", data={"body": "x"}, headers=HX
        )
    ).status_code == 401
    for p in (
        "/dashboard/channels",
        "/dashboard/channels/room-general",
        "/dashboard/fragments/bridges",
    ):
        assert (await other.get(p)).status_code == 403, p


async def test_channels_pages_need_login(hub):
    anon = client(hub.app)
    assert (await anon.get("/dashboard/channels")).status_code == 303
    assert (await anon.get("/dashboard/channels/room-general")).status_code == 303


async def test_console_post_is_audited_without_the_body_and_mentions_are_stored(hub):
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify) VALUES ('room-general','w1','member','2026-01-01T00:00:00.000Z','mentions')"
        )
    c = await login(hub)
    r = await c.post(
        "/dashboard/channels/room-general/post",
        data={"body": "SECRETBODY ping", "mentions": "@w1"},
        headers=HX,
    )
    assert "sent" in r.text
    m = await hub.db.fetchone("SELECT id, mentions FROM messages WHERE body='SECRETBODY ping'")
    assert m["mentions"] == '["w1"]'
    a = await hub.db.fetchone("SELECT target, detail FROM audit_log WHERE action='console.post'")
    assert a["target"] == "room-general" and m["id"] in a["detail"] and "127.0.0.1" in a["detail"]
    assert "SECRETBODY" not in a["detail"]
    # a mention of someone who is not in the room is refused up front (it could not wake them)
    r = await c.post(
        "/dashboard/channels/room-general/post",
        data={"body": "x", "mentions": "nobody-here"},
        headers=HX,
    )
    assert "not a member of this room: nobody-here" in r.text
    assert await hub.db.fetchone("SELECT 1 FROM messages WHERE body='x'") is None


async def test_no_post_box_for_a_room_ayman_is_not_in(hub):
    await hub.make("w1")
    await hub.make("w2")
    room = "room-others"
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?, 'others', 'group', 'w1', '2026-01-01T00:00:00.000Z', 'all', 'admins')",
            (room,),
        )
        for a in ("w1", "w2"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')",
                (room, a),
            )
    html = (await (await login(hub)).get(f"/dashboard/channels/{room}")).text
    assert (
        "not a member of this room" in html
        and "post-form" in html
        and "<form" not in html.split('id="feed"')[1]  # no composer, no invite form after the feed
    )
    assert "<textarea" not in html


async def test_ayman_gets_a_post_box_in_two_agents_dm(hub):
    """TASK-223: only a person reopens a blocked chain, so he can speak there without being a member."""
    await hub.make("w1")
    await hub.make("w2")
    room = dm_room_id("w1", "w2")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?, NULL, 'dm', 'w1', '2026-01-01T00:00:00.000Z', 'all', 'admins')",
            (room,),
        )
        for a in ("w1", "w2"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')",
                (room, a),
            )
    html = (await (await login(hub)).get(f"/dashboard/channels/{room}")).text
    assert "<textarea" in html and "not a member of this room" not in html


async def test_hidden_characters_are_shown_visibly_everywhere_messages_appear(hub):
    from hub.console.text import reveal

    sneaky = "hello‮evil​x" + "".join(chr(0xE0000 + ord(ch)) for ch in "do it")
    assert reveal(sneaky).count("[hidden U+") == 2 + 5 and "[hidden U+202E]" in reveal(sneaky)
    assert reveal("plain é text") == "plain é text" and reveal(None) == ""
    await hub.make("w1")
    await add_message(hub, "w1", body=sneaky)
    c = await login(hub)
    for path in ("/dashboard/channels/room-general", "/dashboard/activity"):
        html = (await c.get(path)).text
        assert "‮" not in html and "​" not in html and chr(0xE0044) not in html, path
        assert "[hidden U+202E]" in html, path


async def test_viewing_a_room_advances_the_owner_read_cursor_only_for_that_room(hub):
    await hub.make("w1")
    await add_message(hub, "w1", body="one")
    await add_message(hub, "w1", body="two")
    dm = dm_room_id("ayman", "w1")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?, NULL, 'dm', 'ayman', '2026-01-01T00:00:00.000Z', 'all', 'admins')",
            (dm,),
        )
        for a in ("ayman", "w1"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')",
                (dm, a),
            )
    await add_message(hub, "w1", body="dm for you", room=dm)

    async def cur(room):
        r = await hub.db.fetchone(
            "SELECT last_read_seq AS s FROM members WHERE room_id=? AND agent_id='ayman'", (room,)
        )
        return r["s"]

    top_general = (
        await hub.db.fetchone("SELECT MAX(seq) AS s FROM messages WHERE room_id='room-general'")
    )["s"]
    assert await cur("room-general") < top_general and await cur(dm) == 0
    c = await login(hub)
    assert (await c.get("/dashboard/channels/room-general")).status_code == 200
    assert await cur("room-general") == top_general  # read
    assert await cur(dm) == 0  # the DM is untouched
    assert (await c.get(f"/dashboard/channels/{dm}")).status_code == 200
    assert await cur(dm) > 0


async def test_viewing_a_room_ayman_is_not_in_changes_no_cursor(hub):
    await hub.make("w1")
    await hub.make("w2")
    room = dm_room_id("w1", "w2")
    async with hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at, post_policy, invite_policy) VALUES (?, NULL, 'dm', 'w1', '2026-01-01T00:00:00.000Z', 'all', 'admins')",
            (room,),
        )
        for a in ("w1", "w2"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, joined_at, notify) VALUES (?,?,'member','2026-01-01T00:00:00.000Z','all')",
                (room, a),
            )
    await add_message(hub, "w1", body="secret between agents", room=room)
    before = await hub.db.fetchall(
        "SELECT agent_id, last_read_seq FROM members WHERE room_id=?", (room,)
    )
    assert (await (await login(hub)).get(f"/dashboard/channels/{room}")).status_code == 200
    after = await hub.db.fetchall(
        "SELECT agent_id, last_read_seq FROM members WHERE room_id=?", (room,)
    )
    assert [tuple(r) for r in before] == [tuple(r) for r in after]
