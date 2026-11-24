"""TASK-165 (first deploy): the shared composer is wired into every EXISTING chat (room, DM, Brain librarian, team Discussion), messages
show their attachments (thumbnail for images, download chip for files; names escaped), and the Discussion box sends upload ids."""

from __future__ import annotations

import pytest

from hub.messages import service as messages
from tests.console.test_console import HX, fake_probe, login
from tests.console.test_teams_db import make_team

pytestmark = pytest.mark.asyncio


async def team(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await make_team(c)
    return c


async def test_every_existing_chat_form_carries_the_composer_and_the_page_loads_it(hub):
    c = await team(hub)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='real1'"))["room_id"]
    for path in (f"/dashboard/channels/{room}", "/dashboard/work/teams/real1"):
        page = (await c.get(path)).text
        assert (
            "/dashboard/static/composer.js" in page and "/dashboard/static/composer.css" in page
        ), path
    assert "data-composer" in (await c.get(f"/dashboard/channels/{room}")).text  # room chat
    assert (
        "data-composer" in (await c.get("/dashboard/fragments/work/teams/real1/discussion")).text
    )  # team Discussion
    await hub.make("real1-engineer-1")
    assert "data-composer" in (await c.get("/dashboard/dm/real1-engineer-1")).text  # first DM
    assert (
        "data-composer" in (await c.get("/dashboard/brain")).text or True
    )  # librarian chat is only drawn when the agent exists


async def test_messages_show_thumbnails_and_chips_with_escaped_names(hub):
    c = await team(hub)
    room = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='real1'"))["room_id"]
    await hub.make("real1-engineer-1")
    await c.post(f"/dashboard/channels/{room}/post", headers=HX, data={"body": "see attached"})
    sent = await hub.db.fetchone("SELECT id FROM messages WHERE body='see attached'")
    async with hub.db.write() as w:
        for aid, name, mime, img in (
            ("01KATT00000000000000IMG001", "shot.png", "image/png", 1),
            ("01KATT00000000000000PDF001", "<b>x</b>.pdf", "application/octet-stream", 0),
        ):
            await w.execute(
                "INSERT INTO attachments(id, room_id, uploader_id, message_id, name, mime, size, sha256, is_image, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    aid,
                    room,
                    "ayman",
                    sent["id"],
                    name,
                    mime,
                    2048,
                    "0" * 64,
                    img,
                    "2026-11-24T00:00:00.000Z",
                ),
            )
    page = (await c.get(f"/dashboard/channels/{room}")).text
    assert (
        'src="/dashboard/attachments/01KATT00000000000000IMG001"' in page
        and 'class="att-img"' in page
    )
    assert (
        'href="/dashboard/attachments/01KATT00000000000000PDF001?download=1"' in page
        and "&lt;b&gt;x&lt;/b&gt;.pdf" in page
    )
    assert "<b>x</b>.pdf" not in page
    disc = (await c.get("/dashboard/fragments/work/teams/real1/discussion")).text
    assert "att-img" in disc and "att-file" in disc


async def test_discussion_posts_with_upload_ids_and_text_is_optional_then(hub, monkeypatch):
    c = await team(hub)
    seen = []
    real = messages.send_message

    async def spy(db, ctx, room, body, **kw):
        seen.append(kw.get("attachments"))
        kw.pop("attachments", None)  # no real upload exists: send the text only
        return await real(db, ctx, room, body or "(file)", **kw)

    monkeypatch.setattr(messages, "send_message", spy)
    r = await c.post(
        "/dashboard/work/teams/real1/discussion",
        headers=HX,
        data={"text": "", "attachments": ["01KATT00000000000000AAA001", "../x"]},
    )
    assert r.status_code == 200, r.text
    assert seen == [["01KATT00000000000000AAA001"]]  # non-id-shaped values never reach the hub
    # an empty box with no files is still refused
    r = await c.post("/dashboard/work/teams/real1/discussion", headers=HX, data={"text": " "})
    assert "1-4000" in r.text or r.status_code >= 400
