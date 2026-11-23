"""TASK-104: the Agent OS console on the public host behind a PIN: login, lockout, 30-day cookie, every page renders behind the
login, the admin API is not reachable, the DM start, the palette data, the CLI, the home-screen manifest."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from hub.agents import service
from hub.app import create_app
from hub.auth import scopes as sc
from hub.config import Settings
from hub.os import pin as osp
from hub.public.app import create_public_app

ORIGIN = "https://hub-public.example.com"
PIN = "482913"


class Rig:
    def __init__(self, app: Any, pub: httpx.AsyncClient, priv: httpx.AsyncClient) -> None:
        self.app, self.pub, self.priv, self.db = app, pub, priv, app.state.db

    async def login(self, pin: str = PIN, **kw: Any) -> httpx.Response:
        return await self.pub.post("/os/login", data={"pin": pin}, **kw)

    async def logged_in(self) -> httpx.AsyncClient:
        r = await self.login()
        assert r.status_code == 303 and r.headers["location"] == "/dashboard", r.text
        cookie = r.cookies.get("hub_session") or re.search(
            r"hub_session=([^;]+)", r.headers["set-cookie"]
        ).group(1)  # type: ignore[union-attr]
        c = httpx.AsyncClient(
            transport=self.pub._transport,
            base_url=ORIGIN,
            headers={"Cookie": f"hub_session={cookie}"},
        )
        return c


async def make_rig(tmp_path: Path, **over: Any) -> AsyncIterator[Rig]:
    st = Settings(db_path=str(tmp_path / "hub.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True,
                  public_port=0, public_base_url=ORIGIN, **over)  # fmt: skip
    app = create_app(st)
    async with app.router.lifespan_context(app):
        await service.create_permanent(app.state.db, None, id="ayman", kind="human", tier="owner",
                                       scopes=sorted(sc.ALL_SCOPES), allow_owner=True)  # fmt: skip
        await service.create_permanent(app.state.db, "t", id="w1", kind="sdk_worker", tier="local",
                                       scopes=sorted(sc.TIER_MAX_SCOPES["local"]))  # fmt: skip
        pub = create_public_app(app, st, app.state.public_mcp)
        async with (
            httpx.AsyncClient(transport=httpx.ASGITransport(app=pub), base_url=ORIGIN) as pc,
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as vc,
        ):
            yield Rig(app, pc, vc)


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    async for r in make_rig(tmp_path):
        await osp.set_pin(r.db, PIN)
        yield r


@pytest.fixture
async def rig_nopin(tmp_path: Path) -> AsyncIterator[Rig]:
    async for r in make_rig(tmp_path):
        yield r


# ---------------------------------------------------------------- the PIN itself
async def test_a_pin_is_4_to_8_digits_hashed_with_a_salt_and_never_stored_plain(rig):
    for bad in ("123", "123456789", "12345a", "", " 123456", "12 3456"):
        with pytest.raises(osp.PinError):
            await osp.set_pin(rig.db, bad)
    row1 = await rig.db.fetchone("SELECT salt, hash FROM os_pin")
    assert PIN not in (row1["salt"] + row1["hash"]) and len(row1["hash"]) == 64
    await osp.set_pin(rig.db, PIN)  # same PIN again: a NEW salt, a different hash
    row2 = await rig.db.fetchone("SELECT salt, hash FROM os_pin")
    assert row2["salt"] != row1["salt"] and row2["hash"] != row1["hash"]
    assert (
        await osp.check(rig.db, "1.2.3.4", PIN) == "ok"
        and await osp.check(rig.db, "1.2.3.4", "000000") == "bad"
    )
    await osp.clear_pin(rig.db)
    assert await osp.check(rig.db, "1.2.3.4", PIN) == "unset"


# ---------------------------------------------------------------- login on the public host
async def test_the_pin_page_is_public_and_says_when_no_pin_is_set(rig_nopin):
    r = await rig_nopin.pub.get("/os/login")
    assert r.status_code == 200 and "No PIN is set yet" in r.text and "os-pin set" in r.text
    r = await rig_nopin.login()
    assert r.status_code == 503 and "hub_session" not in r.headers.get(
        "set-cookie", ""
    )  # nothing can sign in


async def test_a_right_pin_gives_a_30_day_console_cookie_and_the_console(rig):
    page = await rig.pub.get("/os/login")
    assert (
        page.status_code == 200 and 'name="pin"' in page.text and 'inputmode="numeric"' in page.text
    )
    assert (await rig.pub.get("/os")).headers["location"] == "/os/login"
    r = await rig.login()
    assert r.status_code == 303 and r.headers["location"] == "/dashboard"
    sc_ = r.headers["set-cookie"]
    assert (
        "hub_session=" in sc_
        and "HttpOnly" in sc_
        and "Max-Age=2592000" in sc_
        and "Path=/dashboard" in sc_
        and "samesite=lax" in sc_.lower()
    )
    # over the Funnel (https, proxied) the cookie is Secure
    r2 = await rig.login(headers={"x-forwarded-proto": "https", "x-forwarded-for": "9.9.9.9"})
    assert r2.status_code == 303
    # the session is an ordinary owner token with a 30-day expiry, the audit shows the login
    n = await rig.db.fetchone("SELECT COUNT(*) AS n FROM audit_log WHERE action='os.login'")
    assert n["n"] == 2
    c = await rig.logged_in()
    async with c:
        home = await c.get("/dashboard")
        assert home.status_code == 200 and "AGENT HUB" in home.text and "tabbar" in home.text
        assert (
            await rig.pub.get("/os")
        ).status_code == 303  # no cookie on the plain client: still the PIN page
        assert (await c.get("/os")).headers[
            "location"
        ] == "/dashboard"  # with a cookie: the console


async def test_a_wrong_pin_is_refused_without_a_cookie_and_is_audited(rig):
    r = await rig.login("000000")
    assert (
        r.status_code == 401
        and "not right" in r.text
        and "hub_session" not in r.headers.get("set-cookie", "")
    )
    assert r.headers["cache-control"] == "no-store"
    n = await rig.db.fetchone("SELECT COUNT(*) AS n FROM audit_log WHERE action='os.login_failed'")
    assert n["n"] == 1
    assert (await rig.login("abc")).status_code == 401 and (
        await rig.login("")
    ).status_code == 401  # junk never crashes


async def test_ten_bad_tries_lock_that_source_even_for_the_right_pin_and_positive_control(rig):
    h = {"x-forwarded-for": "7.7.7.7"}
    for _ in range(10):
        assert (await rig.login("000000", headers=h)).status_code == 401
    r = await rig.login("000000", headers=h)
    assert r.status_code == 429 and "Too many tries" in r.text
    assert (
        await rig.login(PIN, headers=h)
    ).status_code == 429  # the right PIN is not even compared while locked
    # another source is not locked (positive control): the lockout is per source
    assert (await rig.login(PIN, headers={"x-forwarded-for": "8.8.8.8"})).status_code == 303
    # the window passes: age the failures and the source is free again
    async with rig.db.write() as c:
        await c.execute("UPDATE os_attempts SET at='2000-01-01T00:00:00.000Z'")
    assert (await rig.login(PIN, headers=h)).status_code == 303


async def test_forty_failures_from_many_sources_lock_everybody(rig):
    for i in range(40):
        await rig.login("000000", headers={"x-forwarded-for": f"10.0.{i // 200}.{i % 200 + 1}"})
    r = await rig.login(PIN, headers={"x-forwarded-for": "11.11.11.11"})
    assert r.status_code == 429  # a distributed guess is stopped too


async def test_a_cross_origin_login_post_is_refused(rig):
    r = await rig.pub.post(
        "/os/login", data={"pin": PIN}, headers={"Origin": "https://evil.example"}
    )
    assert r.status_code == 403


# ---------------------------------------------------------------- behind the login: everything works, nothing admin is reachable
PAGES = [
    "/dashboard",
    "/dashboard/agents",
    "/dashboard/channels",
    "/dashboard/work",
    "/dashboard/brain",
    "/dashboard/security",
    "/dashboard/setup",
]


async def test_every_console_page_renders_200_behind_the_pin_on_the_public_host(rig):
    async with await rig.logged_in() as c:
        for p in PAGES:
            r = await c.get(p)
            assert r.status_code == 200, (p, r.status_code)
            assert (
                '<nav class="tabbar"' in r.text
                and 'id="palette"' in r.text
                and "/dashboard/static/os.css" in r.text
                and "viewport-fit=cover" in r.text
            ), p
            assert 'rel="manifest"' in r.text and "apple-touch-icon" in r.text, p
        for p in (
            "/dashboard/fragments/statusbar",
            "/dashboard/fragments/needs",
            "/dashboard/fragments/online",
            "/dashboard/fragments/agent-cards",
            "/dashboard/palette.json",
        ):
            assert (await c.get(p)).status_code == 200, p
        # the admin API is NOT forwarded, whatever the cookie
        for p in ("/v1/agents", "/v1/inbox", "/mcp-admin", "/docs", "/openapi.json"):
            assert (await c.get(p)).status_code == 404, p
        # the owner-token login page never appears here
        r = await c.get("/dashboard/login")
        assert r.status_code == 303 and r.headers["location"] == "/os/login"


async def test_a_console_cookie_that_is_not_a_valid_token_gets_nothing_and_goes_back_to_the_pin_page(
    rig,
):
    async with httpx.AsyncClient(
        transport=rig.pub._transport,
        base_url=ORIGIN,
        headers={"Cookie": "hub_session=ahk_notatoken"},
    ) as c:
        r = await c.get("/dashboard")
        assert r.status_code in (303, 401, 403) and "AGENT HUB" not in r.text
        if r.status_code == 303:
            assert (
                r.headers["location"] == "/os/login"
            )  # the hub's own redirect to the token page is rewritten


async def test_the_home_screen_manifest_and_icons_are_public(rig):
    m = await rig.pub.get("/os/manifest.webmanifest")
    d = m.json()
    assert (
        m.status_code == 200
        and d["display"] == "standalone"
        and d["start_url"] == "/dashboard"
        and d["short_name"] == "Agent OS"
    )
    for size in (180, 192, 512):
        i = await rig.pub.get(f"/os/icon-{size}.png")
        assert (
            i.status_code == 200
            and i.content[:8] == b"\x89PNG\r\n\x1a\n"
            and i.headers["content-type"] == "image/png"
        )
    assert (await rig.pub.get("/os/icon-999.png")).status_code == 404
    assert "<svg" in (await rig.pub.get("/os/icon.svg")).text
    assert (await rig.pub.get("/dashboard/static/os.css")).status_code == 200 and (
        await rig.pub.get("/dashboard/static/os.js")
    ).status_code == 200


async def test_the_console_is_not_forwarded_when_the_setting_is_off(tmp_path):
    async for r in make_rig(tmp_path, os_public_enabled=False):
        assert (await r.pub.get("/os/login")).status_code == 404
        assert (await r.pub.get("/dashboard")).status_code == 404
        assert (await r.priv.get("/os/login")).status_code == 200  # the private app still has it


# ---------------------------------------------------------------- chat and the DM start from the phone
async def test_start_a_dm_from_an_agent_card_and_chat_in_it(rig):
    async with await rig.logged_in() as c:
        assert (
            "/dashboard/dm/w1" in (await c.get("/dashboard/agents")).text
        )  # the Message button on the card
        new = await c.get("/dashboard/dm/w1")
        assert (
            new.status_code == 200
            and "New message to" in new.text
            and 'hx-post="/dashboard/dm/w1/post"' in new.text
        )
        assert (await c.get("/dashboard/dm/nobody")).status_code == 404 and (
            await c.get("/dashboard/dm/ayman")
        ).status_code == 404
        # sending needs the htmx header + same origin (CSRF), like every console POST
        assert (await c.post("/dashboard/dm/w1/post", data={"body": "hello"})).status_code == 403
        sent = await c.post(
            "/dashboard/dm/w1/post",
            data={"body": "hello w1 from the phone"},
            headers={"HX-Request": "true", "Origin": ORIGIN},
        )
        assert (
            sent.status_code == 204
            and sent.headers["hx-redirect"] == "/dashboard/channels/dm:ayman:w1"
        )
        again = await c.get("/dashboard/dm/w1")
        assert (
            again.status_code == 303
            and again.headers["location"] == "/dashboard/channels/dm:ayman:w1"
        )
        room = await c.get("/dashboard/channels/dm:ayman:w1")
        assert (
            room.status_code == 200
            and 'class="bubbles"' in room.text
            and "hello w1 from the phone" in room.text
        )
        assert '<li class="me"' in room.text  # my own message is on the right
        # replying in the room works too
        r = await c.post(
            "/dashboard/channels/dm:ayman:w1/post",
            data={"body": "second"},
            headers={"HX-Request": "true", "Origin": ORIGIN},
        )
        assert r.status_code == 200 and "sent" in r.text
        assert (
            await rig.db.fetchone("SELECT COUNT(*) AS n FROM audit_log WHERE action='console.dm'")
        )["n"] == 1


async def test_a_dm_the_hub_refuses_is_reported_not_redirected(rig, monkeypatch):
    from hub.messages import service as messages
    from hub.rooms.errors import HubError

    async def refuse(*a, **k):
        raise HubError(403, "recipient does not accept messages")

    monkeypatch.setattr(messages, "send_dm", refuse)
    async with await rig.logged_in() as c:
        r = await c.post(
            "/dashboard/dm/w1/post",
            data={"body": "hi"},
            headers={"HX-Request": "true", "Origin": ORIGIN},
        )
        assert r.status_code == 200 and "not sent" in r.text and "hx-redirect" not in r.headers


async def test_the_palette_data_lists_agents_and_rooms_for_the_owner_only(rig):
    async with await rig.logged_in() as c:
        d = (await c.get("/dashboard/palette.json")).json()
        assert {"id": "w1"} in d["agents"] and any(r["label"] == "#general" for r in d["rooms"])
        assert "ayman" not in [
            a["id"] for a in d["agents"]
        ]  # humans and the system agent are not message targets
    async with httpx.AsyncClient(
        transport=rig.pub._transport, base_url=ORIGIN
    ) as anon:  # no cookie jar
        assert (await anon.get("/dashboard/palette.json")).status_code == 303  # the PIN page
    assert (await rig.priv.get("/dashboard/palette.json")).status_code in (401, 403)


# ---------------------------------------------------------------- the CLI
def test_the_cli_sets_clears_and_reports_the_pin(tmp_path):
    from typer.testing import CliRunner

    from hub.cli import app as cli

    db = str(tmp_path / "cli.db")
    run = CliRunner()
    assert run.invoke(cli, ["init", "--db", db]).exit_code == 0
    r = run.invoke(cli, ["os-pin", "status", "--db", db])
    assert "NOT set" in r.output
    r = run.invoke(cli, ["os-pin", "set", "--pin", "12ab56", "--db", db])
    assert r.exit_code == 1 and "4 to 8 digits" in r.output
    r = run.invoke(cli, ["os-pin", "set", "--pin", "123456", "--db", db])
    assert (
        r.exit_code == 0 and "PIN set" in r.output and "123456" not in r.output
    )  # the PIN is never echoed
    assert "set 20" in run.invoke(cli, ["os-pin", "status", "--db", db]).output
    assert run.invoke(cli, ["os-pin", "clear", "--db", db]).exit_code == 0
    assert "NOT set" in run.invoke(cli, ["os-pin", "status", "--db", db]).output
    assert json.dumps(1)  # keep json import used
    assert asyncio.get_event_loop_policy() is not None


# ---------------------------------------------------------------- Brain search + librarian status (the OS Brain page)
async def test_brain_search_shows_titles_and_links_only_and_never_note_text(rig):
    from hub.console import brain as brain_mod

    calls = []

    async def search(q):
        calls.append(q)
        return {"results": [
            {"title": "Plan <b>one</b>", "type": "plan", "domain": "work", "summary": "NOTE BODY TEXT", "body": "SECRET BODY",
             "modified_time": "2026-01-01T00:00:00.000Z", "web_url": "https://drive.google.com/file/d/abc/view"},
            {"title": "Evil", "type": "note", "domain": "x", "web_url": "javascript:alert(1)"},
        ]}  # fmt: skip

    rig.app.state.console_brain = brain_mod.BrainView(lambda: _raise(), search_fetch=search)
    async with await rig.logged_in() as c:
        r = await c.get("/dashboard/brain/search", params={"q": "  plan   one  "})
        assert r.status_code == 200 and calls == ["plan one"]
        assert (
            "Plan &lt;b&gt;one&lt;/b&gt;" in r.text
            and "https://drive.google.com/file/d/abc/view" in r.text
        )
        assert (
            "NOTE BODY TEXT" not in r.text
            and "SECRET BODY" not in r.text
            and "javascript:" not in r.text
        )
        n = await rig.db.fetchone(
            "SELECT detail FROM audit_log WHERE action='console.brain_search'"
        )
        assert (
            "plan" not in n["detail"] and '"len"' in n["detail"]
        )  # the query text is not audited, only its length
        empty = await c.get("/dashboard/brain/search", params={"q": "   "})
        assert empty.status_code == 200 and calls == ["plan one"]  # an empty query asks nothing
    async with httpx.AsyncClient(transport=rig.pub._transport, base_url=ORIGIN) as anon:
        assert (await anon.get("/dashboard/brain/search", params={"q": "x"})).status_code == 303


async def test_brain_search_failure_is_a_reason_not_a_traceback(rig):
    from hub.console import brain as brain_mod

    async def boom(q):
        raise brain_mod.BrainFetchError("unreachable")

    rig.app.state.console_brain = brain_mod.BrainView(lambda: _raise(), search_fetch=boom)
    async with await rig.logged_in() as c:
        r = await c.get("/dashboard/brain/search", params={"q": "anything"})
        assert (
            r.status_code == 200
            and "Search unavailable" in r.text
            and "not reachable" in r.text
            and "Traceback" not in r.text
        )


async def test_the_brain_page_has_the_search_box_and_the_librarian_card_when_it_exists(rig):
    from hub.console import brain as brain_mod

    rig.app.state.console_brain = brain_mod.BrainView(lambda: _raise())
    async with await rig.logged_in() as c:
        page = (await c.get("/dashboard/brain")).text
        # TASK-131: the Brain page is the graph; search on top, the Librarian is a tab of the side panel (chat + status)
        assert 'hx-get="/dashboard/brain/search"' in page and 'data-tab="lib"' in page
        assert (
            "no <code>librarian</code> agent" in (await c.get("/dashboard/brain/librarian")).text
        )  # no such agent yet
        await service.create_permanent(
            rig.db,
            "t",
            id="librarian",
            kind="claude_code",
            tier="local",
            scopes=["hub:read", "hub:send"],
        )
        assert 'id="lib-form"' in (await c.get("/dashboard/brain/librarian")).text


async def _raise():
    from hub.console import brain as brain_mod

    raise brain_mod.BrainFetchError("no_token")
