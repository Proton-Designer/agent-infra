"""TASK-165: message attachments. Upload gate (size before parse, room permission), send claim rules, envelope, download rules,
path-traversal names, MCP get_attachment, the pending sweep."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from hub.agents.service import create_permanent
from hub.messages import attachments as att
from tests.mcp.conftest import Env, parse, with_env

pytestmark = pytest.mark.asyncio
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def api(env: Env) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=env.app), base_url="http://test")


def H(env: Env, who: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {env.tokens[who]}"}


async def up(env, c, who, path, name, data, mime="application/pdf"):
    return await c.post(path, files={"file": (name, data, mime)}, headers=H(env, who))


async def pair(env):
    for a in ("alice", "bob", "carol"):
        await env.agent(a)


@with_env
async def test_upload_send_envelope_download_and_path_traversal_name(env: Env):
    await pair(env)
    async with api(env) as c:
        r = await up(env, c, "alice", "/v1/dm/bob/attachments", "../../etc/passwd", b"%PDF-1.4 hi")
        assert r.status_code == 201, r.text
        a = r.json()
        assert (
            a["name"] == "passwd"
            and a["size"] == 11
            and a["image"] is False
            and a["mime"] == "application/pdf"
        )
        stored = list((att.attachments_root(env.app.state.settings)).rglob("*"))
        assert [p.name for p in stored if p.is_file()] == [
            a["id"]
        ]  # ULID on disk, never the client's name
        img = (
            await up(env, c, "alice", "/v1/dm/bob/attachments", "p.png", PNG, "image/png")
        ).json()
        fake = (
            await up(env, c, "alice", "/v1/dm/bob/attachments", "x.png", b"not a png", "image/png")
        ).json()
        assert img["image"] is True and fake["image"] is False
        sent = await c.post(
            "/v1/dm/bob/messages",
            json={"body": "", "attachments": [a["id"], img["id"], fake["id"]]},
            headers=H(env, "alice"),
        )
        assert sent.status_code == 201, sent.text
        hist = (
            await c.get(f"/v1/rooms/{sent.json()['room_id']}/messages", headers=H(env, "bob"))
        ).json()
        (m,) = hist["messages"]
        assert m["content"] == "" and [x["id"] for x in m["attachments"]] == sorted(
            [a["id"], img["id"], fake["id"]]
        )
        assert set(m["attachments"][0]) == {"id", "name", "mime", "size", "image", "preview"}
        # download: member only; non-image is a forced attachment, image inline
        d = await c.get(f"/v1/attachments/{a['id']}", headers=H(env, "bob"))
        assert d.status_code == 200 and d.content == b"%PDF-1.4 hi"
        assert (
            d.headers["content-disposition"].startswith("attachment;")
            and d.headers["x-content-type-options"] == "nosniff"
        )
        assert (
            d.headers["content-type"] == "application/octet-stream"
            and d.headers["content-security-policy"] == "sandbox"
        )
        di = await c.get(f"/v1/attachments/{img['id']}", headers=H(env, "bob"))
        assert di.headers["content-type"] == "image/png" and di.headers[
            "content-disposition"
        ].startswith("inline;")
        assert (
            await c.get(f"/v1/attachments/{a['id']}", headers=H(env, "carol"))
        ).status_code == 404
        assert (await c.get("/v1/attachments/nope", headers=H(env, "bob"))).status_code == 404


@with_env
async def test_claim_rules_and_limits(env: Env):
    await pair(env)
    async with api(env) as c:
        a = (
            await up(env, c, "alice", "/v1/dm/bob/attachments", "a.txt", b"x", "text/plain")
        ).json()
        body = lambda ids: {"body": "hi", "attachments": ids}  # noqa: E731
        # someone else's upload, a different room, 6 of them, and a malformed id are all refused
        assert (
            await c.post("/v1/dm/alice/messages", json=body([a["id"]]), headers=H(env, "bob"))
        ).status_code == 422
        assert (
            await c.post("/v1/dm/carol/messages", json=body([a["id"]]), headers=H(env, "alice"))
        ).status_code == 422
        assert (
            await c.post("/v1/dm/bob/messages", json=body(["a"] * 6), headers=H(env, "alice"))
        ).status_code == 422
        assert (
            await c.post("/v1/dm/bob/messages", json=body(["../x"]), headers=H(env, "alice"))
        ).status_code == 422
        ok = await c.post("/v1/dm/bob/messages", json=body([a["id"]]), headers=H(env, "alice"))
        assert ok.status_code == 201
        # an id can be sent once
        assert (
            await c.post("/v1/dm/bob/messages", json=body([a["id"]]), headers=H(env, "alice"))
        ).status_code == 422
        # a failed send claims nothing
        b = (
            await up(env, c, "alice", "/v1/dm/bob/attachments", "b.txt", b"y", "text/plain")
        ).json()
        assert (
            await c.post(
                "/v1/dm/bob/messages", json=body([b["id"], "zzzzzzzzzzzz"]), headers=H(env, "alice")
            )
        ).status_code == 422
        assert (
            await c.post("/v1/dm/bob/messages", json=body([b["id"]]), headers=H(env, "alice"))
        ).status_code == 201
        # empty body without attachments is still refused
        assert (
            await c.post("/v1/dm/bob/messages", json={"body": " "}, headers=H(env, "alice"))
        ).status_code == 422


@with_env
async def test_upload_authorisation_and_size_checks_come_before_the_body(env: Env):
    monkeypatch = pytest.MonkeyPatch()
    await pair(env)
    async with api(env) as c:
        room = (
            await c.post(
                "/v1/rooms",
                json={"name": "priv", "kind": "group", "members": ["bob"]},
                headers=H(env, "alice"),
            )
        ).json()
        r = await up(
            env, c, "carol", f"/v1/rooms/{room['id']}/attachments", "a.txt", b"x", "text/plain"
        )
        assert r.status_code == 403  # not a member
        # Content-Length required / too big: refused before parsing (the body is never read)
        big = await c.post(
            f"/v1/rooms/{room['id']}/attachments",
            content=b"",
            headers={
                **H(env, "alice"),
                "content-length": str(att.MAX_FILE + att.FRAMING + 1),
                "content-type": "multipart/form-data; boundary=x",
            },
        )
        assert big.status_code == 413
        monkeypatch.setattr(att, "MAX_FILE", 1000)
        over = await up(
            env,
            c,
            "alice",
            f"/v1/rooms/{room['id']}/attachments",
            "a.bin",
            b"z" * 1001,
            "application/zip",
        )
        assert over.status_code in (413,)
        assert not [
            p for p in att.attachments_root(env.app.state.settings).rglob("*") if p.is_file()
        ]  # nothing left on disk
        empty = await up(
            env, c, "alice", f"/v1/rooms/{room['id']}/attachments", "e.txt", b"", "text/plain"
        )
        assert empty.status_code == 422
        # a read-only token cannot upload
        async with env.session("alice"):
            pass
        ro = await create_permanent(
            env.app.state.db, None, id="ro", kind="claude_code", tier="local", scopes=["hub:read"]
        )
        r2 = await c.post(
            f"/v1/rooms/{room['id']}/attachments",
            files={"file": ("a.txt", b"x", "text/plain")},
            headers={"Authorization": f"Bearer {ro.token}"},
        )
        assert r2.status_code == 403
    monkeypatch.undo()


@with_env
async def test_mcp_get_attachment_local_path_and_public_content(env: Env):
    await pair(env)
    await env.agent("pubby", kind="chatgpt", tier="public")
    async with api(env) as c:
        room = (
            await c.post(
                "/v1/rooms",
                json={"name": "files", "kind": "group", "members": ["bob", "pubby"]},
                headers=H(env, "alice"),
            )
        ).json()
        txt = (
            await up(
                env,
                c,
                "alice",
                f"/v1/rooms/{room['id']}/attachments",
                "n.txt",
                b"hello notes",
                "text/plain",
            )
        ).json()
        pdf = (
            await up(
                env,
                c,
                "alice",
                f"/v1/rooms/{room['id']}/attachments",
                "n.pdf",
                b"%PDF-1.4 " + b"A" * 300,
                "application/pdf",
            )
        ).json()
        img = (
            await up(
                env, c, "alice", f"/v1/rooms/{room['id']}/attachments", "p.png", PNG, "image/png"
            )
        ).json()
        r = await c.post(
            f"/v1/rooms/{room['id']}/messages",
            json={"body": "files", "attachments": [txt["id"], pdf["id"], img["id"]]},
            headers=H(env, "alice"),
        )
        assert r.status_code == 201, r.text
    async with env.session("bob") as b:
        got = parse(await b.call_tool("get_attachment", {"attachment_id": pdf["id"]}))
        assert (
            got["name"] == "n.pdf"
            and got["path"].endswith(pdf["id"])
            and "content_base64" not in got
        )
        t = parse(await b.call_tool("get_attachment", {"attachment_id": txt["id"]}))
        assert t["content"] == "hello notes" and t["path"]
        env_msgs = parse(await b.call_tool("read_inbox", {}))["messages"]
        assert {x["id"] for x in env_msgs[0]["attachments"]} == {txt["id"], pdf["id"], img["id"]}
    async with env.session("carol") as cc:  # not a member
        res = await cc.call_tool("get_attachment", {"attachment_id": pdf["id"]})
        assert res.is_error
    async with env.session("pubby") as p:
        got = parse(await p.call_tool("get_attachment", {"attachment_id": pdf["id"]}))
        assert "path" not in got and "content_base64" not in got and "PDF" in got["note"]
        got = parse(
            await p.call_tool("get_attachment", {"attachment_id": pdf["id"], "as_base64": True})
        )
        assert got["content_base64"]
        assert (
            parse(await p.call_tool("get_attachment", {"attachment_id": txt["id"]}))["content"]
            == "hello notes"
        )


@with_env
async def test_mcp_send_takes_attachment_ids_and_a_big_file_comes_in_pages(env: Env):
    monkeypatch = pytest.MonkeyPatch()
    await pair(env)
    await env.agent("pubby", kind="chatgpt", tier="public")
    async with api(env) as c:
        a = (
            await up(env, c, "alice", "/v1/dm/bob/attachments", "a.txt", b"x", "text/plain")
        ).json()
    async with env.session("alice") as s:
        sent = parse(
            await s.call_tool(
                "send", {"to_agent": "bob", "text": "see file", "attachments": [a["id"]]}
            )
        )
        assert sent["id"]
    async with env.session("bob") as b:
        (m,) = parse(await b.call_tool("read_inbox", {}))["messages"]
        assert m["attachments"][0]["id"] == a["id"]
    monkeypatch.setattr(att, "MAX_FILE", 400 * 1024)
    async with api(env) as c:
        room = (
            await c.post(
                "/v1/rooms",
                json={"name": "big", "kind": "group", "members": ["pubby"]},
                headers=H(env, "alice"),
            )
        ).json()
        big = (
            await up(
                env,
                c,
                "alice",
                f"/v1/rooms/{room['id']}/attachments",
                "big.zip",
                b"z" * (300 * 1024),
                "application/zip",
            )
        ).json()
        await c.post(
            f"/v1/rooms/{room['id']}/messages",
            json={"body": "big", "attachments": [big["id"]]},
            headers=H(env, "alice"),
        )
    async with env.session("pubby") as p:
        res = await p.call_tool("get_attachment", {"attachment_id": big["id"]})
        got = parse(res)  # text by its bytes, whatever it is called: a page, never the whole
        assert not res.is_error and got["next_offset"] == 40_000 and got["total"] == 300 * 1024
    monkeypatch.undo()


@with_env
async def test_pending_uploads_are_swept_and_capped(env: Env):
    await pair(env)
    async with api(env) as c:
        ids = []
        for i in range(att.MAX_PENDING):
            ids.append(
                (
                    await up(
                        env, c, "alice", "/v1/dm/bob/attachments", f"{i}.txt", b"x", "text/plain"
                    )
                ).json()["id"]
            )
        assert (
            await up(env, c, "alice", "/v1/dm/bob/attachments", "z.txt", b"x", "text/plain")
        ).status_code == 409
        # a pending upload is its uploader's only
        assert (await c.get(f"/v1/attachments/{ids[0]}", headers=H(env, "bob"))).status_code == 404
        assert (
            await c.get(f"/v1/attachments/{ids[0]}", headers=H(env, "alice"))
        ).status_code == 200
    db = env.app.state.db
    async with db.write() as w:
        await w.execute("UPDATE attachments SET created_at='2020-01-01T00:00:00.000Z'")
    assert await att.sweep_pending(db, env.app.state.settings) == att.MAX_PENDING
    assert not [p for p in att.attachments_root(env.app.state.settings).rglob("*") if p.is_file()]


# --- HEIC/HEIF: a JPEG preview made on upload (macOS sips), the original untouched -----------------------------
def _make_heic():
    import shutil
    import struct
    import subprocess
    import tempfile
    import zlib

    if shutil.which("sips") is None:
        pytest.skip("no sips (macOS) to make or convert a HEIC")

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + b"\x40\x80\xc0" * 16 for _ in range(16))
    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 16, 16, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )
    tmp_path = Path(tempfile.mkdtemp())
    src, out = tmp_path / "s.png", tmp_path / "s.heic"
    src.write_bytes(png)
    r = subprocess.run(  # noqa: S603
        ["sips", "-s", "format", "heic", str(src), "--out", str(out)],  # noqa: S607
        capture_output=True, check=False,
    )  # fmt: skip
    if r.returncode != 0 or not out.exists() or out.read_bytes()[4:8] != b"ftyp":
        pytest.skip("sips cannot encode HEIC here")
    return out.read_bytes()


@pytest.mark.macos  # sips makes the HEIC and converts it
@with_env
async def test_heic_gets_a_jpeg_preview_and_the_original_stays_downloadable(env: Env):
    heic = _make_heic()
    await pair(env)
    async with api(env) as c:
        r = await up(env, c, "alice", "/v1/dm/bob/attachments", "IMG_0001.HEIC", heic, "image/heic")
        assert r.status_code == 201, r.text
        a = r.json()
        assert a["mime"] == "image/heic" and a["preview"] is True and a["image"] is False
        await c.post(
            "/v1/dm/bob/messages",
            json={"body": "photo", "attachments": [a["id"]]},
            headers=H(env, "alice"),
        )
        p = await c.get(f"/v1/attachments/{a['id']}?preview=1", headers=H(env, "bob"))
        assert p.status_code == 200 and p.headers["content-type"] == "image/jpeg"
        assert p.content[:3] == b"\xff\xd8\xff" and p.headers["content-disposition"].startswith(
            "inline"
        )
        assert p.headers["x-content-type-options"] == "nosniff"
        o = await c.get(f"/v1/attachments/{a['id']}", headers=H(env, "bob"))
        assert o.content == heic and o.headers["content-type"] == "application/octet-stream"
        assert o.headers["content-disposition"].startswith(
            "attachment"
        )  # the original is a download
        # a stranger gets neither
        assert (
            await c.get(f"/v1/attachments/{a['id']}?preview=1", headers=H(env, "carol"))
        ).status_code == 404


@with_env
async def test_heic_claims_without_heic_bytes_or_with_a_broken_file_are_plain_downloads(env: Env):
    await pair(env)
    async with api(env) as c:
        # declared heic but the bytes are not: no preview promised, stored as a plain file
        r = await up(
            env, c, "alice", "/v1/dm/bob/attachments", "x.heic", b"not a heic file", "image/heic"
        )
        assert (
            r.status_code == 201
            and r.json()["preview"] is False
            and r.json()["mime"] == "application/octet-stream"
        )
        # HEIC magic but undecodable: sips fails, so no preview is promised either
        fake = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1" + b"\x00" * 64
        r = await up(env, c, "alice", "/v1/dm/bob/attachments", "y.heic", fake, "image/heic")
        assert r.status_code == 201 and r.json()["preview"] is False and r.json()["image"] is False
        assert (
            await c.get(f"/v1/attachments/{r.json()['id']}?preview=1", headers=H(env, "alice"))
        ).status_code == 404


def test_heic_magic_detection_is_by_bytes_not_declared_type():
    assert att.heic_mime(b"\x00\x00\x00\x18ftypheic....") == "image/heic"
    assert att.heic_mime(b"\x00\x00\x00\x18ftypmif1....") == "image/heif"
    assert att.heic_mime(b"\x00\x00\x00\x18ftypisom....") is None  # an mp4 is not a HEIC
    assert att.heic_mime(b"GIF89a..........") is None
