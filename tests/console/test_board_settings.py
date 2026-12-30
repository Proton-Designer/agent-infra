"""Board > Settings: there only with the new Board, his own session only, each press once from the button to the database, and
the two-step questions cannot be skipped. A made-up Google: never a real one."""

from __future__ import annotations

import html as html_lib
import re
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from hub.agents import service
from hub.console import board_settings_router
from hub.facts import service as facts
from hub.sources.registry import keychain_item
from tests.collectors.conftest import FakeGoogle
from tests.console.test_console import HX, client, login

DO = "/dashboard/board-settings/"
PAGE = "/dashboard/board/settings"
ATLAS, SAGE = "/claude/atlas", "/claude/sage"
POSTS: dict[str, dict[str, Any]] = {
    "connect": {"source_id": "gmail-business"},
    "signin": {"source_id": "gmail-business"},
    "disconnect": {"source_id": "gmail-business"},
    "forget": {"source_id": "gmail-business"},
    "sorting": {"to": "shadow"},
    "account": {"folder": ATLAS},
    "mode": {"part": "facts", "to": "shadow"},
    "keep": {"days": "30"},
    "find": {"q": "x"},
    "forget-name": {"phrase": "x y z"},
    "chats": {},
    "chat": {"chat_id": "x", "to": "on"},
}


def now() -> datetime:
    return datetime.now(UTC)


async def put(hub, key: str, value: str) -> None:
    async with hub.db.write() as c:
        await facts.put_state(c, key, value, now())


async def state(hub, key: str) -> str | None:
    r = await hub.db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    return r["value"] if r else None


async def source(hub, source_id: str) -> str | None:
    r = await hub.db.fetchone("SELECT state FROM sources WHERE id=?", (source_id,))
    return r["state"] if r else None


@pytest.fixture
async def googles(hub) -> dict[str, FakeGoogle]:
    """In place of the Keychain and Google, for the page and for the hub's own loop."""
    board = hub.app.state.board
    made = {
        "": FakeGoogle(now()),
        keychain_item("gmail", "business"): FakeGoogle(now()),
        keychain_item("drive", "personal"): FakeGoogle(now()),
    }
    for g in made.values():
        g.token = {}  # nobody has signed in
    board.accounts._present = lambda: made[""]  # noqa: SLF001
    board.accounts._other = lambda _which, item: made[item]  # noqa: SLF001
    board.accounts._made.clear()  # noqa: SLF001
    board.collect = replace(board.collect, sorter_accounts=(ATLAS, SAGE))
    return made


@pytest.fixture
async def c(hub, googles) -> httpx.AsyncClient:
    await put(hub, "board_mode", "shadow")
    return await login(hub)


async def press(c: httpx.AsyncClient, what: str, **data: Any) -> str:
    r = await c.post(DO + what, data=data, headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="board-root"' in r.text and "style=" not in r.text and "<script" not in r.text
    return r.text


async def page(c: httpx.AsyncClient) -> str:
    r = await c.get(PAGE)
    assert r.status_code == 200, r.text
    return r.text


def said(text: str) -> tuple[str, str]:
    m = re.search(r'data-qa="board-said" data-at="([^"]+)">(.*?)</p>', text, re.S)
    assert m, "the page says nothing"
    return m[1], html_lib.unescape(m[2])


def token(text: str) -> str:
    m = re.search(r'name="ct" value="([^"]+)"', text)
    assert m, "no question was asked"
    return m[1]


def row(text: str, source_id: str) -> str:
    return text.split(f'data-qa-id="{source_id}"')[1].split('data-qa="settings-')[0]


# ---- who, and whether at all
async def test_without_the_new_board_there_is_no_such_page(hub, googles):
    mine = await login(hub)
    for mode in (None, "off", "nonsense"):
        if mode:
            await put(hub, "board_mode", mode)
        assert (await mine.get(PAGE)).status_code == 404
        for path, data in POSTS.items():
            assert (await mine.post(DO + path, data=data, headers=HX)).status_code == 404, path
    await put(hub, "board_mode", "on")
    assert (await mine.get(PAGE)).status_code == 200
    old = await mine.get("/dashboard/board")  # MENU: the present page is now Home and "About you"
    assert (old.status_code, old.headers["location"]) == (303, "/dashboard")
    assert (await mine.get("/dashboard/board/about")).status_code == 200


async def test_only_his_own_session_and_a_press_needs_the_header(hub, c):
    agent = await hub.make("alpha")
    boss = await service.create_permanent(
        hub.db, None, id="boss", kind="claude_code", tier="owner", scopes=["admin", "hub:read"], allow_owner=True,
    )  # fmt: skip
    anon = client(hub.app)
    before = await hub.db.fetchall("SELECT key, value FROM hub_state ORDER BY key")
    assert (await anon.get(PAGE)).status_code == 303
    for who in (agent, boss.token):
        a = client(hub.app, cookies={"hub_session": who})
        assert (await a.get(PAGE)).status_code == 403
        for path, data in POSTS.items():
            assert (await a.post(DO + path, data=data, headers=HX)).status_code == 403, path
    routes = board_settings_router.router.routes
    paths = {r.path.removeprefix(DO) for r in routes if r.path.startswith(DO)}  # type: ignore[attr-defined]
    assert paths == set(POSTS)  # a new press has to be added here
    for path, data in POSTS.items():
        assert (await anon.post(DO + path, data=data, headers=HX)).status_code == 401, path
        assert (await c.post(DO + path, data=data)).status_code == 403, path
        far = {**HX, "Origin": "https://elsewhere.test"}
        assert (await c.post(DO + path, data=data, headers=far)).status_code == 403, path
    assert await hub.db.fetchall("SELECT key, value FROM hub_state ORDER BY key") == before
    assert await hub.db.fetchall("SELECT * FROM sources") == []


async def test_the_page_as_it_is_first(hub, c):
    r = await c.get(PAGE)
    assert "default-src 'self'" in r.headers["content-security-policy"]
    body = r.text.split('id="board-root"')[1].split("</main>")[0]
    assert "style=" not in body and "<script" not in body
    for group in ("Email", "Calendar and files", "Messages", "Later"):
        assert f'<h3 class="n-g">{group}</h3>' in body
    tabs = body.split('<nav class="n-tabs"')[1].split("</nav>")[0]
    assert '<a href="/dashboard/board/settings" class="on" aria-current="page">Settings</a>' in tabs
    assert '<a href="/dashboard/board/owners">Owners</a>' in tabs
    assert "Not connected." in row(body, "gmail-business")
    assert "Choose chats" in row(body, "imessage") and ">Connect<" not in row(body, "imessage")
    assert "Not planned yet" in row(body, "school-outlook") and "dim" in body
    assert "Not chosen" in body and ">atlas</option>" in body and ">sage</option>" in body
    assert body.count('data-qa="board-part"') == 6 and body.count('data-qa="board-switch"') == 2
    assert 'name="days" min="1" max="3650" required value="90"' in body
    assert await hub.db.fetchall("SELECT * FROM sources") == []  # looking writes nothing


# ---- sources
async def test_connect_shows_the_command_and_sees_the_sign_in_by_itself(hub, c, googles):
    asked = await press(c, "connect", source_id="gmail-business")
    assert "uv run python scripts/board_connect_google.py gmail business" in asked
    assert 'hx-trigger="every 5s"' in asked and await source(hub, "gmail-business") is None
    waiting = await c.post(DO + "signin", data={"source_id": "gmail-business"}, headers=HX)
    assert waiting.status_code == 204 and not waiting.text
    googles[keychain_item("gmail", "business")].token = {"gmail": "g2"}
    done = await press(c, "signin", source_id="gmail-business")
    assert said(done) == ("sources", "Signed in and connected. It starts at now.")
    assert 'hx-trigger="every 5s"' not in done and await source(hub, "gmail-business") == "on"
    assert "Disconnect Business Gmail" in done and "Connect Business Gmail" not in done
    rows = await hub.db.fetchall("SELECT target FROM audit_log WHERE action='board.source_connect'")
    assert [r["target"] for r in rows] == ["gmail-business"]


async def disconnected(c: httpx.AsyncClient, source_id: str) -> str:
    ask = await press(c, "disconnect", source_id=source_id)
    return await press(c, "disconnect", source_id=source_id, ct=token(ask)) if 'name="ct"' in ask and "Also delete" not in ask else ask  # fmt: skip


@pytest.mark.parametrize(
    ("sid", "key", "part", "stops"),
    [
        ("gmail-personal", "collect_gmail_mode", "gmail", "mail and flight news"),
        ("calendar", "collect_calendar_mode", "calendar", "calls and flights"),
    ],
)
async def test_what_a_part_reads_is_asked_about_before_it_stops(hub, c, sid, key, part, stops):
    def of_part(text: str) -> str:
        return text.split(f'data-qa="board-part" data-qa-id="{part}"')[1].split('data-qa="board-part"')[0]  # fmt: skip

    await put(hub, key, "on")
    assert "Disconnected under" not in of_part(await page(c))
    for ct in ("", "forged"):
        ask = await press(c, "disconnect", source_id=sid, ct=ct)
        assert "Disconnect " in ask and stops in ask and "Keep it" in ask
        assert await source(hub, sid) is None  # nothing stopped yet
    done = await press(c, "disconnect", source_id=sid, ct=token(ask))
    assert said(done)[1] == "Disconnected. Nothing more is read."
    assert await source(hub, sid) == "off" and "Disconnected under" in of_part(await page(c))


async def test_a_sign_in_panel_from_before_a_disconnect_connects_nothing(hub, c, googles):
    def drawn(text: str) -> str:
        return re.search(r'name="drawn" value="([^"]*)"', text).group(1)  # type: ignore[union-attr]

    mine = drawn(await press(c, "connect", source_id="gmail-business"))
    await press(c, "disconnect", source_id="gmail-business")  # in another tab
    googles[keychain_item("gmail", "business")].token = {"gmail": "g2"}
    for old in (mine, "off|2020-01-01T00:00:00.000Z"):
        late = await press(c, "signin", source_id="gmail-business", drawn=old)
        assert "meanwhile" in said(late)[1] and 'hx-trigger="every 5s"' not in late
        assert await source(hub, "gmail-business") == "off"
    assert said(await press(c, "connect", source_id="gmail-business"))[1].startswith("Connected")


async def test_disconnect_then_offers_to_delete_what_was_stored(hub, c, googles):
    googles[""].token = {"gmail": "g1", "calendar": "c1"}
    assert said(await press(c, "connect", source_id="gmail-personal"))[1].startswith("Connected")
    async with hub.db.write() as w:
        await w.execute(
            "INSERT INTO sort_queue(source_id, outside_id, thread_id, arrived_at, queued_at)"
            " VALUES ('gmail-personal','m1','t','2027-01-01T00:00:00.000Z','2027-01-01T00:00:00.000Z')"
        )
    offer = await disconnected(c, "gmail-personal")
    assert "Also delete what was stored from Personal Gmail?" in offer and "Keep it" in offer
    assert said(offer)[1] == "Disconnected. Nothing more is read."
    assert await source(hub, "gmail-personal") == "off"
    assert "Delete what was stored from Personal Gmail" in await page(c)
    for ct in ("", "forged"):
        again = await press(c, "forget", source_id="gmail-personal", ct=ct)
        assert "Also delete what was stored" in again
        assert len(await hub.db.fetchall("SELECT * FROM sort_queue")) == 1
    done = await press(c, "forget", source_id="gmail-personal", ct=token(offer))
    assert said(done)[1] == "Deleted: 1 stored entry."
    assert await hub.db.fetchall("SELECT * FROM sort_queue") == []
    assert "already done" in said(await press(c, "forget", source_id="gmail-personal", ct=token(offer)))[1]  # fmt: skip


async def test_an_unknown_source_is_said_not_done(hub, c):
    for what in ("connect", "disconnect"):
        assert said(await press(c, what, source_id="school-outlook"))[1].startswith(
            "Nothing changed"
        )
    assert "choose at least one chat" in said(await press(c, "connect", source_id="imessage"))[1]
    assert await hub.db.fetchall("SELECT * FROM sources") == []


# ---- sorting
async def test_sorting_needs_an_account_and_is_asked_before_words_go_to_claude(hub, c):
    assert "choose the Claude account" in said(await press(c, "sorting", to="on"))[1]
    assert await state(hub, "sorter_mode") is None
    assert "not on the list" in said(await press(c, "account", folder="/etc"))[1]
    assert said(await press(c, "account", folder=SAGE)) == ("sorting", "Saved.")
    assert await state(hub, "sorter_account") == SAGE and "selected>sage" in await page(c)
    trial = await press(c, "sorting", to="shadow")
    assert "Try sorting?" in trial and await state(hub, "sorter_mode") is None
    assert said(await press(c, "sorting", to="shadow", ct=token(trial)))[1] == "Sorting: trial."
    ask = await press(c, "sorting", to="on", ct="forged")
    assert "Switch on sorting?" in ask and await state(hub, "sorter_mode") == "shadow"
    assert said(await press(c, "sorting", to="on", ct=token(ask)))[1] == "Sorting: on."
    assert said(await press(c, "sorting", to="off"))[1] == "Sorting: off."
    assert await state(hub, "sorter_mode") == "off"
    assert "sorting is off" in said(await press(c, "account", folder=""))[1]
    assert (await c.post(DO + "sorting", data={"to": "all"}, headers=HX)).status_code == 400


# ---- parts, privacy, facts
async def test_the_parts_and_switches_change_as_on_the_board_page(hub, c):
    assert said(await press(c, "mode", part="facts", to="shadow")) == ("status", "Facts: trial.")
    asked = await press(c, "mode", part="facts", to="on")
    assert "Switch on: Facts?" in asked and f'hx-post="{DO}mode"' in asked
    assert await state(hub, "facts_mode") == "shadow"
    assert said(await press(c, "mode", part="facts", to="on", ct=token(asked)))[1] == "Facts: on."
    ask = await press(c, "mode", part="titles", to="on")
    done = await press(c, "mode", part="titles", to="on", ct=token(ask))
    assert 'aria-checked="true" aria-label="Titles in pushes"' in done
    assert (
        await c.post(DO + "mode", data={"part": "x", "to": "on"}, headers=HX)
    ).status_code == 400


async def test_keep_for_days(hub, c):
    for bad in ("", "0", "3651", "ten", "-1", "1e3", "²"):
        assert "from 1 to 3650" in said(await press(c, "keep", days=bad))[1], bad
    assert await state(hub, "board_keep_days") is None
    assert said(await press(c, "keep", days="030")) == ("privacy", "Saved: kept for 30 days.")
    assert await state(hub, "board_keep_days") == "30" and 'value="30"' in await page(c)


async def test_what_agents_know_can_be_looked_up_and_forgotten(hub, c):
    from tests.console.test_board import HIM

    await put(hub, "facts_mode", "on")
    await facts.add_subject(hub.db, HIM, "Harbor Cafe", "venture", [], now())
    assert "Harbor Cafe" in await press(c, "find", q="Harbor Cafe")
    assert "Nothing goes by that name" in await press(c, "find", q="Nobody")
    ask = await press(c, "forget-name", phrase="Harbor Cafe")
    assert f'hx-post="{DO}forget-name"' in ask and "for good?" in ask
    done = await press(c, "forget-name", phrase="Harbor Cafe", ct=token(ask))
    assert said(done)[1].startswith("Forgotten")
    assert await hub.db.fetchall("SELECT * FROM fact_subjects WHERE name='Harbor Cafe'") == []


async def test_typed_words_come_back_escaped(hub, c):
    text = await press(c, "find", q="<img src=x onerror=alert(1)>")
    assert "<img src=x" not in text and "&lt;img" in text


async def test_the_public_host_serves_it_only_behind_the_pin(tmp_path):
    from hub.app import create_app
    from hub.config import Settings

    origin = "https://hub.example.test"
    st = Settings(db_path=str(tmp_path / "p.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True, public_port=0, public_base_url=origin)  # fmt: skip
    app = create_app(st)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app.state.public_app)
        async with httpx.AsyncClient(transport=transport, base_url=origin) as pub:
            assert (await pub.get(PAGE)).headers["location"] == "/os/login"
            for path, data in POSTS.items():
                r = await pub.post(DO + path, data=data, headers=HX)
                assert r.status_code == 303 and r.headers["location"] == "/os/login", path
