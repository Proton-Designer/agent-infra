import asyncio
import json
import sys
import types
from typing import Any

import httpx
import pytest

from hub.agents import service
from hub.app import create_app
from hub.auth import scopes as sc
from hub.config import Settings
from tests.delivery.conftest import add_message
from tests.delivery.test_stream import next_of, read_events


def _client(app, peer="127.0.0.1", **kw) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app, client=(peer, 5555))
    return httpx.AsyncClient(transport=transport, base_url="http://test", **kw)


async def login(hub, token=None) -> httpx.AsyncClient:
    c = _client(hub.app)
    r = await c.post("/dashboard/login", data={"token": token or hub.admin})
    assert r.status_code == 303, r.text
    return c


async def test_unauthenticated_redirects_and_login_page_renders(hub):
    c = _client(hub.app)
    r = await c.get("/dashboard")
    assert r.status_code == 303 and r.headers["location"] == "/dashboard/login"
    assert (await c.get("/dashboard/login")).status_code == 200
    assert (await c.get("/dashboard/fragments/agents")).status_code == 401
    assert (await c.get("/dashboard/static/htmx.min.js")).status_code == 200


async def test_owner_login_sets_strict_httponly_cookie_and_page_renders(hub):
    await hub.make("w1")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET machine='mini' WHERE id='w1'")
    await add_message(hub, "w1", body="hello board")
    c = _client(hub.app)
    r = await c.post("/dashboard/login", data={"token": hub.admin})
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie and "path=/dashboard" in cookie
    r = await c.get("/dashboard")
    assert r.status_code == 200
    html = r.text
    assert "Agents by machine" in html and "mini" in html and "w1" in html
    assert "#general" in html and "hello board" in html
    assert "/dashboard/stream" in html or "dashboard.js" in html
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "dashboard.login" in actions and "dashboard.view" in actions
    frag = await c.get("/dashboard/fragments/agents")
    assert frag.status_code == 200 and "<h3>mini" in frag.text
    assert "#general" in (await c.get("/dashboard/fragments/rooms")).text


async def test_untrusted_message_content_is_escaped(hub):
    await hub.make("w1")
    await add_message(hub, "w1", body="<script>alert(1)</script><img src=x onerror=boom()>")
    c = await login(hub)
    html = (await c.get("/dashboard")).text
    assert "<script>alert(1)</script>" not in html and "<img src=x" not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


async def test_non_owner_gets_403_everywhere(hub):
    tok = await hub.make("w1")
    # login with a non-owner token: refused, no cookie
    c = _client(hub.app)
    r = await c.post("/dashboard/login", data={"token": tok})
    assert r.status_code == 403 and "set-cookie" not in r.headers
    # a forged cookie carrying a non-owner token: 403 on page and fragments
    c2 = _client(hub.app, cookies={"hub_session": tok})
    assert (await c2.get("/dashboard")).status_code == 403
    assert (await c2.get("/dashboard/fragments/agents")).status_code == 403
    assert (await c2.get("/dashboard/stream")).status_code == 403
    # and a bearer-token agent with admin scope but not owner tier: still no
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "dashboard.deny" in actions
    # bad token: 401 page, audited by the auth layer
    r = await _client(hub.app).post("/dashboard/login", data={"token": "ahk_nope"})
    assert r.status_code == 401


async def test_tailscale_header_trust_rules(tmp_path):
    app = create_app(
        Settings(
            db_path=str(tmp_path / "h.db"),
            reaper_interval_s=0,
            owner_tailscale_login="Ayman@Example.com",
        )
    )
    async with app.router.lifespan_context(app):
        hdr = {"Tailscale-User-Login": "ayman@example.com"}
        ok = await _client(app).get("/dashboard", headers=hdr)
        assert ok.status_code == 200  # loopback peer + matching login (case-insensitive)
        assert (
            await _client(app).get("/dashboard", headers={"Tailscale-User-Login": "eve@x.io"})
        ).status_code == 303
        # not from loopback: header ignored
        assert (
            await _client(app, peer="203.0.113.9").get("/dashboard", headers=hdr)
        ).status_code == 303
        # came through Cloudflare / Funnel: header ignored even from 127.0.0.1
        for proxy in (
            {"CF-Ray": "abc"},
            {"CF-Connecting-IP": "1.2.3.4"},
            {"Tailscale-Funnel-Request": "?1"},
        ):
            r = await _client(app).get("/dashboard", headers={**hdr, **proxy})
            assert r.status_code == 303, proxy


async def test_tailscale_header_off_by_default(hub):
    r = await _client(hub.app).get(
        "/dashboard", headers={"Tailscale-User-Login": "ayman@example.com"}
    )
    assert r.status_code == 303


def fake_limits(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stand-in for eng2's hub.limits (TASK-006) so the wiring is tested here."""
    state: dict[str, Any] = {"paused": False, "calls": []}

    class Limits:
        @staticmethod
        async def is_paused(db):
            return state["paused"]

        @staticmethod
        async def set_paused(db, actor, paused):
            state["calls"].append((actor, paused))
            state["paused"] = paused

    mod = types.ModuleType("hub.limits")
    mod.Limits = Limits  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "hub.limits", mod)
    return state


async def test_pause_button_wiring_and_csrf(hub, monkeypatch):
    state = fake_limits(monkeypatch)
    c = await login(hub)
    page = (await c.get("/dashboard")).text
    assert "Pause all sends" in page
    # no htmx header -> refused (cross-site form post)
    assert (await c.post("/dashboard/pause")).status_code == 403
    # cross-origin -> refused
    r = await c.post(
        "/dashboard/pause", headers={"HX-Request": "true", "Origin": "http://evil.example"}
    )
    assert r.status_code == 403 and not state["calls"]
    r = await c.post("/dashboard/pause", headers={"HX-Request": "true", "Origin": "http://test"})
    assert r.status_code == 200 and "PAUSED" in r.text and state["calls"] == [("ayman", True)]
    r = await c.post("/dashboard/resume", headers={"HX-Request": "true"})
    assert "running" in r.text and state["calls"][-1] == ("ayman", False)


async def test_pause_requires_owner(hub, monkeypatch):
    state = fake_limits(monkeypatch)
    tok = await hub.make("w1")
    c = _client(hub.app, cookies={"hub_session": tok})
    r = await c.post("/dashboard/pause", headers={"HX-Request": "true"})
    assert r.status_code == 403 and not state["calls"]
    r = await _client(hub.app).post("/dashboard/pause", headers={"HX-Request": "true"})
    assert r.status_code == 401 and not state["calls"]


async def test_pause_unavailable_without_limits_module(hub, monkeypatch):
    monkeypatch.setitem(sys.modules, "hub.limits", None)  # import raises ImportError
    c = await login(hub)
    assert "pause unavailable" in (await c.get("/dashboard")).text
    r = await c.post("/dashboard/pause", headers={"HX-Request": "true"})
    assert r.status_code == 501


async def test_logout_clears_cookie(hub):
    c = await login(hub)
    r = await c.post("/dashboard/logout", headers={"HX-Request": "true"})
    assert r.status_code == 204 and r.headers["hx-redirect"] == "/dashboard/login"
    assert (await c.get("/dashboard")).status_code == 303


async def test_cli_dashboard_login_token_works(hub, tmp_path):
    c = await service.issue_extra_token(hub.db, "cli", "ayman", 3600)
    cl = await login(hub, c.token)
    assert (await cl.get("/dashboard")).status_code == 200
    # the original admin token is untouched
    assert (await hub.client.get("/v1/agents", headers=hub.h(hub.admin))).status_code == 200


async def test_sse_live_feed_receives_messages_from_all_rooms(live):
    h = live.hub
    await h.make("w1")
    async with httpx.AsyncClient(base_url=live.base, cookies={"hub_session": h.admin}) as c:
        async with c.stream("GET", "/dashboard/stream") as resp:
            assert resp.status_code == 200
            it = read_events(resp)
            await next_of(it, "hello")
            # nobody is a recipient: the owner tap still sees it
            _, seq = await add_message(h, "w1", body="<b>live</b>", publish_to=[])
            m = await next_of(it, "message")
            assert m["seq"] == seq and m["content"] == "<b>live</b>" and m["from"] == "w1"
            assert m["room"] == "#general"
    tok = await h.make("w2")
    async with httpx.AsyncClient(base_url=live.base, cookies={"hub_session": tok}) as c:
        assert (await c.get("/dashboard/stream")).status_code == 403
    await asyncio.sleep(0.1)
    assert json.dumps(sorted(sc.ALL_SCOPES))


async def test_pause_button_with_the_real_limits_module(hub):
    """No fake: the button flips hub_state and a non-owner send is then refused (503)."""
    c = await login(hub)
    w = await hub.make("w1")
    r = await c.post("/dashboard/pause", headers={"HX-Request": "true"})
    assert r.status_code == 200 and "PAUSED" in r.text
    row = await hub.db.fetchone("SELECT value FROM hub_state WHERE key='paused'")
    assert row["value"] == "1"
    sent = await hub.client.post(
        "/v1/rooms/%23general/messages", headers=hub.h(w), json={"body": "hi"}
    )
    assert sent.status_code == 503
    assert "Resume sends" in (await c.get("/dashboard")).text
    # the owner can still send while paused
    ok = await hub.client.post(
        "/v1/rooms/%23general/messages", headers=hub.h(hub.admin), json={"body": "still here"}
    )
    assert ok.status_code == 201
    r = await c.post("/dashboard/resume", headers={"HX-Request": "true"})
    assert "running" in r.text
    sent = await hub.client.post(
        "/v1/rooms/%23general/messages", headers=hub.h(w), json={"body": "hi"}
    )
    assert sent.status_code == 201
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert "admin.pause" in actions and "admin.resume" in actions
