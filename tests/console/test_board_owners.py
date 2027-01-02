"""BOARD A: the Owners tab: his own session only, nothing while the board is off, words escaped, each press once from the
button to the database."""

from __future__ import annotations

import html as html_lib
import json
import re
from typing import Any

import httpx
import pytest

from hub.agents import service
from hub.console import board_owners_router, confirm
from tests.console.test_console import HX, client, login

URL = "/dashboard/board/owners"
DO = "/dashboard/board/"
EVIL = "<img src=x onerror=alert(1)>\"'"
POSTS: dict[str, dict[str, Any]] = {
    "alerts": {"to": "stop"},
    "owners/pick": {"domain": "", "op": "add", "owner": "agent:atlas"},
    "owners/domain": {"name": "Garden"},
    "owners/edit": {"domain": "x", "name": "Garden"},
    "owners/remove": {"domain": "x"},
    "owners/clash": {"value": "ask"},
    "owners/speaker": {"agent": "atlas", "to": "on"},
    "owners/category": {"name": "Deadlines", "effect": "now"},
    "owners/effect": {"category": "x", "value": "now"},
    "owners/entry": {"category": "x", "op": "add", "name": "a"},
    "owners/drop": {"category": "x"},
}
COUNTED = ("domains", "domain_owners", "board_categories", "hub_state", "audit_log")


@pytest.fixture(autouse=True)
def fresh():
    confirm._used.clear()  # noqa: SLF001


@pytest.fixture
async def c(hub):
    hub.app.state.settings.board = "shadow"
    await hub.make("atlas")
    await hub.make("sage")
    async with (
        hub.db.write() as w
    ):  # assistants, not the background services `make` makes: they are offered as speakers
        await w.execute("UPDATE agents SET kind='claude_app' WHERE id IN ('atlas','sage')")
    mine = await login(hub)
    yield mine
    await mine.aclose()


async def press(c: httpx.AsyncClient, path: str, /, **data: Any) -> str:
    r = await c.post(DO + path, data=data, headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="bn-root"' in r.text and "style=" not in r.text and "<script" not in r.text
    return r.text


def said(page: str) -> tuple[str, str]:
    m = re.search(r'data-qa="board-said" data-at="([^"]+)">(.*?)</p>', page, re.S)
    assert m, "the page says nothing"
    return m[1], html_lib.unescape(m[2])


def token(page: str) -> str:
    m = re.search(r'name="ct" value="([^"]+)"', page)
    assert m, "no question was asked"
    return m[1]


async def one(hub, sql: str, *params: Any) -> Any:
    r = await hub.db.fetchone(sql, params)
    return r[0] if r else None


async def domain(hub, name: str) -> str:
    return await one(hub, "SELECT id FROM domains WHERE name=?", name)


async def counts(hub) -> list[int]:
    return [await one(hub, f"SELECT COUNT(*) FROM {t}") for t in COUNTED]  # noqa: S608


def label(page: str, name: str) -> str:
    m = re.search(rf'aria-label="Who owns {name}: ([^"]*)"', page)
    assert m, name
    return html_lib.unescape(m[1])


@pytest.mark.guard
async def test_every_press_is_listed_here():
    paths = {r.path.removeprefix(DO) for r in board_owners_router.router.routes if "POST" in r.methods}  # type: ignore[attr-defined]  # fmt: skip
    assert paths == set(POSTS)


async def test_while_the_board_is_off_there_is_nothing_and_nothing_is_written(hub):
    agent = await hub.make("atlas")
    mine = await login(hub)
    before = await counts(hub)
    for who in (mine, client(hub.app), client(hub.app, cookies={"hub_session": agent})):
        assert (await who.get(URL)).status_code == 404
        for path, data in POSTS.items():
            assert (await who.post(DO + path, data=data, headers=HX)).status_code == 404, path
    assert await counts(hub) == before
    # hub_state switches it on and off again without a restart
    async with hub.db.write() as c:
        await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('board_mode','shadow','')")  # fmt: skip
    assert (await mine.get(URL)).status_code == 200
    async with hub.db.write() as c:
        await c.execute("UPDATE hub_state SET value='off' WHERE key='board_mode'")
    assert (await mine.get(URL)).status_code == 404


async def test_the_present_board_is_as_it_was(hub, c):
    r = await c.get("/dashboard/board")
    # the files that any page may fetch ahead while idle are listed in a <template>: not part of this page
    page = re.sub(r"<template id=\"screen-scripts\".*?</template>", "", r.text)
    assert r.status_code == 200 and 'id="board-root"' in page and "board-next" not in page


async def test_only_his_own_session_gets_in_and_a_press_needs_the_header(hub, c):
    agent = await hub.make("alpha")
    boss = await service.create_permanent(
        hub.db, None, id="boss", kind="claude_code", tier="owner", scopes=["admin", "hub:read"], allow_owner=True,
    )  # fmt: skip
    before = (await counts(hub))[:4]
    anon = client(hub.app)
    assert (await anon.get(URL)).status_code == 303
    for tok in (agent, boss.token):
        a = client(hub.app, cookies={"hub_session": tok})
        assert (await a.get(URL)).status_code == 403
        for path, data in POSTS.items():
            assert (await a.post(DO + path, data=data, headers=HX)).status_code == 403, path
    for path, data in POSTS.items():
        assert (await anon.post(DO + path, data=data, headers=HX)).status_code == 401, path
        assert (await c.post(DO + path, data=data)).status_code == 403, path
        far = {**HX, "Origin": "https://elsewhere.test"}
        assert (await c.post(DO + path, data=data, headers=far)).status_code == 403, path
    assert (await counts(hub))[:4] == before


async def test_the_first_visit_shows_the_starting_content(hub, c):
    r = await c.get(URL)
    assert r.status_code == 200 and "default-src 'self'" in r.headers["content-security-policy"]
    page = html_lib.unescape(r.text)
    for want in (
        "Who owns what", "School", "Brew Grit", "Haiku isn’t sure", "When two agents find the same thing",
        "Who may speak for you", "What counts as important", "Important people", "Add a category",
        "/dashboard/board/owners", "/dashboard/board/settings", "Alerts on", "board-next.js",
    ):  # fmt: skip
        assert want in page, want
    assert "style=" not in r.text
    assert label(r.text, "School") == "Not decided" and label(r.text, "things that fit no domain") == "Ask me"  # fmt: skip
    for name in ("board-next.js", "board-next.css"):
        assert (await c.get(f"/dashboard/static/{name}")).status_code == 200


async def test_ticking_owners(hub, c):
    await c.get(URL)
    top, part = await domain(hub, "Business"), await domain(hub, "Tenure")
    page = await press(c, "owners/pick", domain=top, op="add", owner="agent:sage")
    assert label(page, "Business") == "sage" and label(page, "Tenure") == "sage"
    assert "sage · same as Business" in page and "Same as Business" in page
    page = await press(c, "owners/pick", domain=part, op="add", owner="agent:atlas")
    assert label(page, "Tenure") == "atlas"
    page = await press(c, "owners/pick", domain=part, op="add", owner="me:ayman")
    assert "Make lead" in page and "Leads" in page
    page = await press(c, "owners/pick", domain=part, op="lead", owner="me:ayman")
    assert label(page, "Tenure") == "You, atlas"
    page = await press(c, "owners/pick", domain=part, op="same")
    assert label(page, "Tenure") == "sage"
    page = await press(c, "owners/pick", domain="", op="add", owner="agent:atlas")
    assert label(page, "things that fit no domain") == "atlas"
    page = await press(c, "owners/pick", domain=top, op="add", owner="agent:nobody")
    assert said(page) == ("domains", "Nothing changed: there is no such agent or team.")
    page = await press(c, "owners/pick", domain="gone", op="add", owner="agent:atlas")
    assert said(page) == ("domains", "Nothing changed: it is no longer there.")
    async with hub.db.write() as db:
        await db.execute("UPDATE agents SET revoked_at='2027-01-01T00:00:00.000Z' WHERE id='sage'")
    page = (await c.get(URL)).text
    assert label(page, "Business") == "sage (gone)" and 'value="agent:sage"' not in page
    page = await press(c, "owners/pick", domain=top, op="remove", owner="agent:sage")
    assert label(page, "Business") == "Not decided"


async def test_adding_renaming_and_removing_a_domain(hub, c):
    await c.get(URL)
    top = await domain(hub, "Business")
    page = await press(c, "owners/domain", name="Garden")
    assert said(page) == ("domains", "Added: Garden.")
    page = await press(c, "owners/domain", name="garden")
    assert said(page)[1] == "Nothing changed: you already have that domain."
    assert 'value="garden"' in page  # what he typed is still there
    page = await press(c, "owners/domain", name="Kite", parent=top)
    assert re.search(rf'id="sub-{top}">', page)  # open: no `hidden`
    garden = await domain(hub, "Garden")
    page = await press(c, "owners/edit", domain=garden, name="Plot", what="Seeds and soil")
    assert "Seeds and soil" in page and await domain(hub, "Plot") == garden

    ask = await press(c, "owners/remove", domain=top)
    assert "Remove Business?" in ask and "Its 4 parts" in ask and await domain(hub, "Business")
    ct = token(ask)
    await press(c, "owners/domain", name="Late", parent=top)  # more would go: asked again
    again = await press(c, "owners/remove", domain=top, ct=ct)
    assert said(again)[1].startswith("Nothing changed") and await domain(hub, "Business")
    ct = token(again)
    done = await press(c, "owners/remove", domain=top, ct=ct)
    assert said(done) == ("domains", "Removed.") and not await domain(hub, "Tenure")
    assert said(await press(c, "owners/remove", domain=top, ct=ct))[1].endswith("no longer there.")
    assert not await domain(hub, "Business")
    page = (await c.get(URL)).text
    assert "Brew Grit" not in page  # does not come back


async def test_hostile_words_are_escaped_and_cleaned(hub, c):
    await c.get(URL)
    await press(c, "owners/domain", name=EVIL[:30])
    new = await one(hub, "SELECT id FROM domains ORDER BY position DESC, created_at DESC LIMIT 1")
    await press(c, "owners/edit", domain=new, name="a‮b​c", what=EVIL)
    assert await one(hub, "SELECT name FROM domains WHERE id=?", new) == "abc"
    await press(c, "owners/category", name=EVIL, what=EVIL, effect="now")
    cat = await one(hub, "SELECT id FROM board_categories WHERE builtin IS NULL")
    await press(c, "owners/entry", category=cat, op="add", name=EVIL)
    async with hub.db.write() as db:  # a team's name comes from elsewhere
        await db.execute(
            "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES ('evil',?,'mini','running','','')",
            (f"{EVIL}‮x",),
        )
    await press(c, "owners/pick", domain=new, op="add", owner="team:evil")
    page = (await c.get(URL)).text
    assert "<img" not in page and "onerror=alert(1)>" not in page and "‮" not in page
    assert "&lt;img" in page and "[hidden U+202E]" in page
    for values in re.findall(r"hx-vals='([^']*)'", page):
        json.loads(html_lib.unescape(values))  # a quote in a name does not break out of it
    for what, data in (
        ("owners/domain", {"name": "x" * 61}),
        ("owners/category", {"name": "x" * 61, "effect": "now"}),
        ("owners/entry", {"category": cat, "op": "add", "name": "x" * 500}),
    ):
        assert said(await press(c, what, **data))[1].startswith("Nothing changed")
    r = await c.post(DO + "owners/domain", data={"name": "x" * 100_000}, headers=HX)
    assert r.status_code == 422


async def test_categories_clash_speakers_and_alerts(hub, c):
    await c.get(URL)
    words = await one(hub, "SELECT id FROM board_categories WHERE builtin='words'")
    page = await press(c, "owners/entry", category=words, op="add", name="Board Meeting")
    assert "board meeting" in page
    assert await one(hub, "SELECT value FROM hub_state WHERE key='collect_critical_words'") == '["board meeting"]'  # fmt: skip
    await press(c, "owners/entry", category=words, op="remove", name="board meeting")
    assert await one(hub, "SELECT value FROM hub_state WHERE key='collect_critical_words'") == "[]"
    await press(c, "owners/effect", category=words, value="digest")
    assert await one(hub, "SELECT effect FROM board_categories WHERE id=?", words) == "digest"
    assert said(await press(c, "owners/drop", category=words))[1].startswith("Nothing changed")

    await press(c, "owners/category", name="Deadlines", effect="now")
    cat = await one(hub, "SELECT id FROM board_categories WHERE builtin IS NULL")
    ask = await press(c, "owners/drop", category=cat)
    assert "Remove Deadlines?" in ask
    assert said(await press(c, "owners/drop", category=cat, ct="made.up.token"))[1].startswith("Nothing changed")  # fmt: skip
    assert said(await press(c, "owners/drop", category=cat, ct=token(ask))) == ("categories", "Removed.")  # fmt: skip

    await press(c, "owners/clash", value="ask")
    assert await one(hub, "SELECT value FROM hub_state WHERE key='board_clash'") == "ask"

    page = await press(c, "owners/speaker", agent="atlas", to="on")
    assert said(page) == ("speakers", "atlas may speak for you.")
    await press(c, "owners/speaker", agent="sage", to="on")
    await press(c, "owners/speaker", agent="atlas", to="off")
    assert await one(hub, "SELECT value FROM hub_state WHERE key='speaks_for_owner'") in (None, '["sage"]')  # fmt: skip
    from hub.trust import service as trust

    assert await trust.speakers(hub.db) == ["sage"]
    assert said(await press(c, "owners/speaker", agent="nobody", to="on"))[1].startswith("Nothing changed")  # fmt: skip

    for to, shown in (("stop", "Alerts off"), ("resume", "Alerts on")):
        r = await c.post(DO + "alerts", data={"to": to}, headers=HX)
        assert r.status_code == 200 and shown in r.text and r.text.lstrip().startswith("<button")
        assert shown in (await c.get(URL)).text
