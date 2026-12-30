"""The console's menu (MENU): six entries once the new Board is on, every page of the old nine still a tab away, the old
Board page's questions on Home; off and shadow keep the old menu."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from hub.trust import service as trust
from tests.console.test_board_settings import put
from tests.console.test_console import HX, login

SIX = [
    ("/dashboard", "Home"), ("/dashboard/work", "Work"), ("/dashboard/channels", "Chat"), ("/dashboard/agents", "Agents"),
    ("/dashboard/brain", "Brain"), ("/dashboard/board/settings", "Settings"),
]  # fmt: skip
AGENTS_TABS = {"/dashboard/agents": "Agents", "/dashboard/board/owners": "Who owns what"}
SETTINGS_TABS = {
    "/dashboard/board/settings": "Sources and sorting", "/dashboard/rules": "Agent rules",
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


async def test_the_trial_tab_shows_only_while_the_sorter_is_not_off(hub):
    await put(hub, "board_mode", "on")
    c = await login(hub)
    assert "/dashboard/board/trial" not in _tabs((await c.get("/dashboard/rules")).text)
    board = hub.app.state.board
    board.collect = replace(board.collect, sorter_accounts=("/claude/atlas",))
    await put(hub, "sorter_account", "/claude/atlas")
    await put(hub, "sorter_mode", "shadow")
    assert _tabs((await c.get("/dashboard/rules")).text)["/dashboard/board/trial"] == "Trial"


async def test_home_has_the_old_pages_questions_and_a_press_redraws_them(hub):
    await put(hub, "board_mode", "on")
    await put(hub, trust.MODE_KEY, "on")
    c = await login(hub)
    home = (await c.get("/dashboard")).text
    assert 'id="home-board"' in home and 'data-qa="board-needs"' not in home
    async with hub.db.write() as db:
        await trust.open_tap(db, trust.MONEY, "the hosting plan", "sage", datetime.now(UTC))
    home = (await c.get("/dashboard")).text
    assert (
        "Questions for you" in home
        and 'data-qa="board-tap"' in home
        and "Nothing else is waiting for you." in home
    )
    about = (await c.get("/dashboard/board/about")).text
    assert 'data-qa="board-needs"' not in about and "What agents know about you" in about
    r = await c.post(
        "/dashboard/board-do/item",
        data={"item_id": "0" * 26, "press": "done"},
        headers=HX | {"HX-Target": "home-board"},
    )
    assert r.status_code == 200 and 'id="board-root"' not in r.text
    assert 'id="home-board"' in r.text and "it is no longer there" in r.text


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
    assert 'id="home-board"' not in (await c.get("/dashboard")).text
