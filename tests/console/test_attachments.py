"""TASK-165: the console half of attachments: the owner uploads (CSRF, Content-Length, DM or room), sends with ids through the
existing post forms, the message fragment carries the list, and downloads it."""

from __future__ import annotations

import pytest

from tests.console.test_console import HX, client, fake_probe, login

pytestmark = pytest.mark.asyncio
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


async def test_owner_uploads_to_a_dm_sends_and_downloads(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    c = await login(hub)
    r = await c.post(
        "/dashboard/attachments?to=w1", headers=HX, files={"file": ("shot.png", PNG, "image/png")}
    )
    assert r.status_code == 201, r.text
    a = r.json()
    assert a["image"] is True and a["name"] == "shot.png"
    pdf = (
        await c.post(
            "/dashboard/attachments?to=w1",
            headers=HX,
            files={"file": ("a b.pdf", b"%PDF-1.4", "application/pdf")},
        )
    ).json()
    s = await c.post(
        "/dashboard/dm/w1/post", headers=HX, data={"body": "", "attachments": [a["id"], pdf["id"]]}
    )
    assert s.status_code in (200, 204), s.text
    row = await hub.db.fetchone(
        "SELECT m.id, m.sender_id, m.body FROM messages m JOIN attachments x ON x.message_id=m.id WHERE x.id=?",
        (a["id"],),
    )
    assert row["sender_id"] == "ayman" and row["body"] == ""
    d = await c.get(f"/dashboard/attachments/{a['id']}")
    assert (
        d.status_code == 200
        and d.content == PNG
        and d.headers["content-disposition"].startswith("inline")
    )
    d2 = await c.get(f"/dashboard/attachments/{pdf['id']}?download=1")
    assert (
        d2.headers["content-disposition"].startswith("attachment;")
        and "a%20b.pdf" in d2.headers["content-disposition"]
    )
    from hub.messages import attachments as att

    (env,) = await att.attach(hub.db, [{"id": row["id"]}])
    assert sorted(x["id"] for x in env["attachments"]) == sorted([a["id"], pdf["id"]])


async def test_console_upload_needs_the_owner_csrf_and_a_target(hub):
    hub.app.state.console_probe = fake_probe()
    await hub.make("w1")
    anon = client(hub.app)
    assert (
        await anon.post(
            "/dashboard/attachments?to=w1",
            headers=HX,
            files={"file": ("a.txt", b"x", "text/plain")},
        )
    ).status_code == 401
    assert (await anon.get("/dashboard/attachments/x")).status_code == 401
    c = await login(hub)
    assert (
        await c.post("/dashboard/attachments?to=w1", files={"file": ("a.txt", b"x", "text/plain")})
    ).status_code in (400, 403)  # no HX header
    assert (
        await c.post(
            "/dashboard/attachments", headers=HX, files={"file": ("a.txt", b"x", "text/plain")}
        )
    ).status_code == 422
    assert (
        await c.post(
            "/dashboard/attachments?to=ghost",
            headers=HX,
            files={"file": ("a.txt", b"x", "text/plain")},
        )
    ).status_code in (403, 404, 422)
    big = await c.post(
        "/dashboard/attachments?to=w1",
        headers={
            **HX,
            "content-length": str(26 * 1024 * 1024 + 70000),
            "content-type": "multipart/form-data; boundary=x",
        },
        content=b"",
    )
    assert big.status_code == 413
    assert (await c.get("/dashboard/attachments/nope")).status_code == 404
