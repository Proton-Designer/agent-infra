"""The console's menu (MENU): six entries once the new Board is on, every page of the old nine still a tab away, the old
Board page's questions on Home; off and shadow keep the old menu."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from hub.console.board_trial_view import MODE_WORDS
from hub.facts import service as facts
from hub.trust import service as trust
from tests.console.test_board_settings import put
from tests.console.test_console import HX, login

SIX = [
    ("/dashboard", "Home"), ("/dashboard/work", "Work"), ("/dashboard/channels", "Chat"), ("/dashboard/agents", "Agents"),
    ("/dashboard/brain", "Brain"), ("/dashboard/board/settings", "Settings"),
]  # fmt: skip
AGENTS_TABS = {"/dashboard/agents": "Agents", "/dashboard/board/owners": "Who owns what"}
SETTINGS_TABS = {
    "/dashboard/board/settings": "Source Ingestion", "/dashboard/board/trial": "Trial", "/dashboard/rules": "Agent rules",
    "/dashboard/security": "Security", "/dashboard/setup": "System", "/dashboard/board/about": "About you",
}  # fmt: skip


def _nav(page: str) -> list[tuple[str, str]]:
    nav = page.split('<nav class="nav"', 1)[1].split("</nav>", 1)[0]
    return re.findall(r'<a href="([^"]+)"[^>]*>.*?<span>([^<]+)</span>', nav)


def _tabs(page: str) -> dict[str, str]:
    strip = page.split('<nav class="n-tabs"', 1)[1].split("</nav>", 1)[0]
    return dict(re.findall(r'<a href="([^"]+)"[^>]*>([^<]+)</a>', strip))


def _lit(page: str) -> tuple[str, str]:
    """The lit entry of the side menu and the title above the page."""
    lit = re.findall(r'<a href="([^"]+)"[^>]*class="on"', page.split('<nav class="nav"', 1)[1].split("</nav>")[0])  # fmt: skip
    return (lit[0] if len(lit) == 1 else f"{len(lit)} lit"), page.split("<h1>", 1)[1].split("</h1>")[0]  # fmt: skip


async def test_on_the_menu_is_the_six_and_every_old_page_is_a_tab(hub):
    await put(hub, "board_mode", "on")
    c = await login(hub)
    home = (await c.get("/dashboard")).text
    assert _nav(home) == SIX
    for tabs, top, title in ((AGENTS_TABS, "/dashboard/agents", "Agents"), (SETTINGS_TABS, "/dashboard/board/settings", "Settings")):  # fmt: skip
        for path, words in tabs.items():
            r = await c.get(path)
            assert r.status_code == 200, path
            assert _nav(r.text) == SIX, path
            assert _tabs(r.text) == tabs, path
            assert f'<a href="{path}" class="on" aria-current="page">{words}</a>' in r.text, path
            assert _lit(r.text) == (top, title), path
    # the phone's bar holds the first four, its More sheet the other two
    sheet = home.split('<div class="sheet" ', 1)[1].split('<div class="machines', 1)[0]
    assert re.findall(r'<a href="([^"]+)"', sheet) == ["/dashboard/brain", "/dashboard/board/settings"]  # fmt: skip
    old = await c.get("/dashboard/board")
    assert (old.status_code, old.headers["location"]) == (303, "/dashboard")


async def test_the_trial_page_stands_while_sorting_is_off_and_says_so_at_its_top(hub):
    """Item 11: what Haiku chooses from and what it learned can be read and set before sorting is switched on."""
    await put(hub, "board_mode", "on")
    c = await login(hub)
    assert _tabs((await c.get("/dashboard/rules")).text)["/dashboard/board/trial"] == "Trial"
    page = (await c.get("/dashboard/board/trial")).text
    assert MODE_WORDS["off"] in page
    board = hub.app.state.board
    board.collect = replace(board.collect, sorter_accounts=("/claude/atlas",))
    await put(hub, "sorter_account", "/claude/atlas")
    await put(hub, "sorter_mode", "shadow")
    page = (await c.get("/dashboard/board/trial")).text
    assert MODE_WORDS["off"] not in page and MODE_WORDS["shadow"] in page


async def _seed(hub) -> str:
    """One tap, one fact question, one call today and one item without a date. The id of the call."""
    now = datetime.now(UTC)
    soon, call, someday = (now + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "01QAITEM000000000000000001", "01QAITEM000000000000000002"  # fmt: skip
    async with hub.db.write() as db:
        await trust.open_tap(db, trust.MONEY, "the hosting plan", "sage", now)
        await db.execute(
            "INSERT INTO fact_questions(id, topic, why, statement, created_at) VALUES (?,?,'name',?,?)",
            ("01QAQUESTION00000000000001", "name:kite", '{"subject": "Blue Kite", "near": []}', facts.iso(now)),
        )  # fmt: skip
        for item, title, start in ((call, "Call with the accountant", soon), (someday, "Renew the passport", None)):  # fmt: skip
            await db.execute(
                "INSERT INTO items(id, kind, state, title, start_at, created_at, updated_at) VALUES (?,'calendar','open',?,?,?,?)",
                (item, title, start, soon, soon),
            )  # fmt: skip
    return call


def _numbers(page: str) -> set[str]:
    """Every place a page says how many things wait for him."""
    found = re.findall(r'id="(?:nav-needs|tab-needs)"[^>]*>(\d+)<', page)
    found += re.findall(r'<b id="pill-needs">(\d+)</b>', page)
    found += re.findall(r'data-qa="needs-count">(\d+)<', page)
    assert len(found) >= 3, found
    return set(found)


async def test_on_taps_and_questions_are_rows_and_one_number_is_said_everywhere(hub):
    await put(hub, "board_mode", "on")
    await put(hub, trust.MODE_KEY, "on")
    await _seed(hub)
    c = await login(hub)
    home = (await c.get("/dashboard")).text
    rows = re.findall(r'data-qa="ny-row" data-key="([^"]+)"', home)
    assert sorted(k.split(":")[0] for k in rows) == ["question", "tap"]
    assert 'id="home-board"' not in home and "Questions for you" not in home
    for path in [
        "/dashboard",
        "/dashboard/work",
        "/dashboard/channels",
        *AGENTS_TABS,
        *SETTINGS_TABS,
    ]:
        assert _numbers((await c.get(path)).text) == {"2"}, path
    tap = next(k for k in rows if k.startswith("tap:"))
    panel = (await c.get(f"/dashboard/home-next/ask/{tap}", headers=HX)).text
    assert (
        "action" not in panel and "/dashboard/board-do/tap" in panel and "the hosting plan" in panel
    )
    r = await c.post(
        "/dashboard/board-do/tap", data={"tap_id": tap.split(":", 1)[1], "answer": "yes"}, headers=HX | {"HX-Target": "hx-root"},
    )  # fmt: skip
    assert r.status_code == 200 and 'id="hx-root"' in r.text and "You said yes" in r.text
    assert _numbers((await c.get("/dashboard/work")).text) == {"1"}


@pytest.mark.guard
async def test_on_an_item_stands_once_in_coming_up_and_opens_a_panel(hub):
    await put(hub, "board_mode", "on")
    call = await _seed(hub)
    c = await login(hub)
    home = (await c.get("/dashboard")).text
    assert home.count("Call with the accountant") == 1
    coming = home.split('data-qa="coming"')[1].split("</section>")[0]
    assert coming.index("Call with the accountant") < coming.index("No date") < coming.index("Renew the passport")  # fmt: skip
    panel = (await c.get(f"/dashboard/home-next/item/{call}", headers=HX)).text
    assert all(f'value="{x}"' in panel for x in ("done", "got_it", "duplicate", "wrong"))
    r = await c.post(
        "/dashboard/board-do/item", data={"item_id": call, "press": "done"}, headers=HX | {"HX-Target": "hx-root"},
    )  # fmt: skip
    assert r.status_code == 200 and 'id="hx-root"' in r.text and "is closed" in r.text
    assert "Call with the accountant" not in r.text


async def test_on_what_agents_know_is_under_about_you_only(hub):
    await put(hub, "board_mode", "on")
    c = await login(hub)
    settings = (await c.get("/dashboard/board/settings")).text
    assert "What agents know about you" not in settings and ">Features</h2>" in settings
    about = (await c.get("/dashboard/board/about")).text
    assert "What agents know about you" in about and 'data-qa="board-needs"' not in about


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_off_and_shadow_keep_the_old_menu(hub, mode):
    await put(hub, "board_mode", mode)
    c = await login(hub)
    page = (await c.get("/dashboard/security")).text
    assert [w for _, w in _nav(page)] == ["Home", "Work", "Chat", "Agents", "Board", "Rules", "Brain", "Security", "Setup"]  # fmt: skip
    assert '<nav class="n-tabs"' not in page
    assert (await c.get("/dashboard/board")).status_code == 200
    about = await c.get("/dashboard/board/about")
    assert (about.status_code, about.headers["location"]) == (303, "/dashboard/board")


async def test_the_old_settings_address_opens_source_ingestion(hub):  # item 10
    await put(hub, "board_mode", "on")
    c = await login(hub)
    page = await c.get("/dashboard/board/settings")
    assert page.status_code == 200
    assert "Source Ingestion" in page.text and "Sources and sorting" not in page.text


@pytest.mark.parametrize("mode", ["off", "on"])
async def test_no_standup_digest_card_on_home(hub, mode):  # item 22
    await put(hub, "board_mode", mode)
    c = await login(hub)
    assert "STANDUP DIGEST" not in (await c.get("/dashboard")).text
    assert (await c.get("/dashboard/fragments/digest")).status_code == 200
