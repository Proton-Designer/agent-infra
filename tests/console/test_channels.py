"""Channels page (TASK-047): rooms/DMs list, bridges panel, room detail, post-as-Ayman through the normal service."""

from __future__ import annotations

import httpx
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
    assert "#general" in html and "ayman ↔ w1" in html
    assert f"/dashboard/channels/{room}" in html
    row = next(x for x in html.split("<tr>") if "ayman ↔ w1" in x)
    assert "<td>1</td>" in row  # one unread DM for ayman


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
    js = (await c.get("/dashboard/static/channels.js")).text
    assert "textContent" in js and "innerHTML" not in js and "room_id" in js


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


async def test_channels_pages_are_not_on_the_public_app_and_need_login(hub):
    anon = client(hub.app)
    assert (await anon.get("/dashboard/channels")).status_code == 303
    assert (await anon.get("/dashboard/channels/room-general")).status_code == 303
    assert isinstance(anon, httpx.AsyncClient)
