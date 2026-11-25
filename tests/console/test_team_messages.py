"""TASK-165 B: the team page Messages panel (a chat as ayman with the lead by default, any member, or the team room), the layout
swap, and the shared composer wiring (attachment ids pass through every console send route; the composer is on every chat form)."""

from __future__ import annotations

import pytest

from hub.console import team_messages
from hub.messages import service as messages
from hub.rooms.service import dm_room_id
from tests.console.test_console import HX, fake_probe, login
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio


async def team(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    for a in (
        "real1-lead-1",
        "real1-engineer-1",
    ):  # the supervisor creates these on provisioning: here they exist already
        await hub.make(a)
    return c


async def test_panel_defaults_to_the_lead_and_switches_to_any_member_or_the_room(hub):
    c = await team(hub)
    h = (await c.get("/dashboard/fragments/work/teams/real1/messages")).text
    assert 'data-with="real1-lead-1"' in h and 'aria-label="Message real1-lead-1"' in h
    assert 'class="msgp-select"' in h and h.count("<option ") >= 3  # lead + engineer + team room
    assert '<option value="real1-lead-1"' in h and h.index('value="real1-lead-1"') < h.index(
        '<option value="room"'
    )
    assert (
        'name="who" value="real1-lead-1"' in h and "data-attach-dm=" in h and "data-composer" in h
    )
    e = (await c.get("/dashboard/fragments/work/teams/real1/messages?who=real1-engineer-1")).text
    assert (
        'aria-label="Message real1-engineer-1"' in e and 'name="who" value="real1-engineer-1"' in e
    )
    r = (await c.get("/dashboard/fragments/work/teams/real1/messages?who=room")).text
    assert 'aria-label="Message the team room"' in r and "data-attach-target=" in r
    f = (await c.get("/dashboard/fragments/work/teams/real1/messages?who=nobody-here")).text
    assert (
        'aria-label="Message real1-lead-1"' in f
    )  # an unknown member falls back to the lead, never to a made-up DM
    assert (await c.get("/dashboard/fragments/work/teams/nope/messages")).status_code in (404, 422)


async def test_sending_goes_to_the_chosen_member_as_ayman_through_the_message_service(hub):
    c = await team(hub)
    p = "/dashboard/work/teams/real1/messages"
    r = await c.post(p, headers=HX, data={"who": "", "body": "hello lead"})
    assert r.status_code == 200 and "hello lead" in r.text
    row = await hub.db.fetchone("SELECT sender_id, room_id FROM messages WHERE body='hello lead'")
    assert row["sender_id"] == "ayman" and row["room_id"] == dm_room_id("ayman", "real1-lead-1")
    r = await c.post(p, headers=HX, data={"who": "real1-engineer-1", "body": "hi engineer"})
    row = await hub.db.fetchone("SELECT room_id FROM messages WHERE body='hi engineer'")
    assert row["room_id"] == dm_room_id("ayman", "real1-engineer-1")
    team_row = await hub.db.fetchone("SELECT room_id FROM teams WHERE id='real1'")
    await c.post(p, headers=HX, data={"who": "room", "body": "to everyone"})
    row = await hub.db.fetchone("SELECT room_id FROM messages WHERE body='to everyone'")
    assert row["room_id"] == team_row["room_id"]
    assert await hub.db.fetchone("SELECT 1 FROM audit_log WHERE action='console.team_message'")
    # nothing to say, nothing attached: nothing sent
    n = (await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages"))["n"]
    r = await c.post(p, headers=HX, data={"who": "", "body": "   "})
    assert "Write something first" in r.text
    assert (await hub.db.fetchone("SELECT COUNT(*) AS n FROM messages"))["n"] == n
    # CSRF: the htmx header is required
    assert (await c.post(p, data={"body": "x"})).status_code == 403


async def test_peer_text_in_the_panel_is_escaped(hub):
    c = await team(hub)
    await c.post(
        "/dashboard/work/teams/real1/messages",
        headers=HX,
        data={"body": "<img src=x onerror=alert(1)>"},
    )
    h = (await c.get("/dashboard/fragments/work/teams/real1/messages")).text
    assert "<img src=x" not in h and "&lt;img src=x" in h


async def test_attachment_ids_pass_through_every_console_send_route(hub, monkeypatch):
    c = await team(hub)
    seen: list[dict] = []
    real_dm, real_msg = messages.send_dm, messages.send_message

    async def spy_dm(db, ctx, to, body, **kw):
        seen.append({"route": "dm", **kw})
        kw.pop("attachments", None)  # the backend half (eng2) is not on this branch: send without
        return await real_dm(db, ctx, to, body, **kw)

    async def spy_msg(db, ctx, room, body, **kw):
        seen.append({"route": "room", **kw})
        kw.pop("attachments", None)
        return await real_msg(db, ctx, room, body, **kw)

    monkeypatch.setattr(messages, "send_dm", spy_dm)
    monkeypatch.setattr(messages, "send_message", spy_msg)
    ids = ["01KATTACH0000000000000AAAA", "01KATTACH0000000000000BBBB"]
    await c.post(
        "/dashboard/work/teams/real1/messages", headers=HX, data={"body": "t", "attachments": ids}
    )
    await c.post(
        "/dashboard/dm/real1-engineer-1/post", headers=HX, data={"body": "d", "attachments": ids}
    )
    await c.post(
        "/dashboard/brain/librarian/post", headers=HX, data={"body": "l", "attachments": ids}
    )
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='real1'"))["room_id"]
    await c.post(
        f"/dashboard/channels/{room}/post", headers=HX, data={"body": "r", "attachments": ids}
    )
    got = {s["route"]: s.get("attachments") for s in seen}
    assert got["dm"] == ids and got["room"] == ids
    # the team route drops ids that are not id-shaped (the hub claims the rest and refuses a stranger's)
    seen.clear()
    await c.post(
        "/dashboard/work/teams/real1/messages",
        headers=HX,
        data={"body": "j", "attachments": ["../../etc/passwd", "01KATTACH0000000000000AAAA"]},
    )
    assert [s for s in seen if s["route"] == "dm"][-1]["attachments"] == [
        "01KATTACH0000000000000AAAA"
    ]


async def test_team_page_layout_messages_left_directives_and_files_right_composer_everywhere(hub):
    c = await team(hub)
    page = (await c.get("/dashboard/work/teams/real1")).text
    assert 'id="msgs"' in page and 'id="disc"' not in page and "team-messages.js" in page
    assert (
        page.index('id="msgs"') < page.index('id="tdirs"') < page.index('id="files"')
    )  # Messages, then Directives, then Files
    assert "msg-cols" in page and "side-col compact" in page
    assert (
        "composer.js" in page and "composer.css" in page
    )  # every console page loads the shared composer
    # every chat form carries the composer hook
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='real1'"))["room_id"]
    assert "data-composer" in (await c.get(f"/dashboard/channels/{room}")).text
    assert "data-composer" in (await c.get("/dashboard/fragments/work/teams/real1/messages")).text


async def test_pick_rules():
    t = {
        "room_id": "R1",
        "lead_agent_id": "L",
        "members": [{"agent_id": "L"}, {"agent_id": "E1"}, {"agent_id": "ayman"}],
    }
    assert team_messages.pick(t, "") == ("dm", "L") and team_messages.pick(t, "E1") == ("dm", "E1")
    assert team_messages.pick(t, "room") == ("room", "R1") and team_messages.pick(t, "zzz") == (
        "dm",
        "L",
    )
    assert team_messages.pick({**t, "lead_agent_id": None}, "") == (
        "room",
        "R1",
    )  # no lead: the team room
    assert (
        team_messages.pick({**t, "members": [{"agent_id": "ayman"}]}, "L")[0] == "room"
    )  # never a DM to a non-member
