"""Four things that read badly on a phone (item 40's notes), each looked at at 390 px and on a wide screen: a team member's name is
whole in the tree, its "⋯" can be pressed with a finger, the ask sheet gives the text the whole row, and on the approve form what a
tick gives stands under its own box. With BOARD_SHOTS=<folder> it takes pictures."""

from __future__ import annotations

import base64
import json
import os
import shutil
import sqlite3
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.console.browser_page import find_browser
from tests.console.test_chat_follow import qa

pytestmark = pytest.mark.serial  # a real browser

CB = "https://chatgpt.com/connector_platform_oauth_redirect"
TITLES = (
    "Lead",
    "Engineer for the public endpoint and sign-in",
    "Engineer for the console on a phone",
)
SIZES = ((390, 844, True), (1280, 900, False))
# the names of the tree that are not shown whole
CUT = """[...document.querySelectorAll('.t-map .tt-node b')].filter(b => b.scrollWidth > b.clientWidth + 1 || b.scrollHeight > b.clientHeight + 1)
  .map(b => b.textContent)"""


# a line under the name that sticks out of its box
OUT = """[...document.querySelectorAll('.t-map .tt-node')].filter(n => n.querySelector('.mono-id').getBoundingClientRect().bottom
  > n.getBoundingClientRect().bottom + 1).length"""


@pytest.fixture(scope="module")
def page() -> Iterator[Any]:
    exe = find_browser()
    if not exe:
        pytest.skip("no browser")
    tmp = Path(tempfile.mkdtemp(prefix="phone-four-")).resolve()
    hub = browser = None
    with pytest.MonkeyPatch.context() as m:
        plain = qa.clean_env
        m.setattr(qa, "clean_env", lambda extra: plain({**extra, "HUB_PUBLIC_OAUTH_ENABLED": "1"}))
        try:
            db = tmp / "hub.db"
            owner = qa.hub_cli(tmp, db, "init")
            for a in ("sh-lead", "sh-eng-1", "sh-eng-2"):
                qa.hub_cli(tmp, db, "agent", "create", a, "--kind", "claude_code")
            hub, port = qa.start_hub_free(tmp, db)
            base = f"http://127.0.0.1:{port}"
            later = "2099-01-01T00:00:00.000Z"
            con = sqlite3.connect(db)
            con.execute(
                "INSERT INTO oauth_clients(client_id,name,redirect_uris,fetched_at,expires_at,registered,auth_method)"
                " VALUES ('dcr-try','Some app',?,?,?,1,'none')",
                (json.dumps([CB]), "2027-01-02T00:00:00.000Z", later),
            )
            con.execute(
                "INSERT INTO oauth_requests(id,secret_hash,client_id,client_name,redirect_uri,scope_requested,resource,code_challenge,"
                "status,created_at,expires_at) VALUES ('01TRY000000000000000ABC123','x','dcr-try','Some app',?,'hub:read hub:send',?,?,"
                "'pending','2027-01-02T12:00:00.000Z',?)",
                (CB, f"{base}/mcp", "c" * 43, later),
            )
            con.commit()
            con.close()
            members = [
                {"key": a, "agent_id": a, "role_title": t, "role_key": "lead" if i == 0 else "engineer", "model": "opus", "window": a}
                | ({"parent_key": "sh-lead"} if i else {})
                for i, (a, t) in enumerate(zip(("sh-lead", "sh-eng-1", "sh-eng-2"), TITLES, strict=True))
            ]  # fmt: skip
            team = {"id": "sh", "name": "Shed", "host": "mini", "mode": "adopted", "tmux_session": "sh", "members": members}  # fmt: skip
            r = httpx.post(f"{base}/v1/teams", json=team, headers={"Authorization": f"Bearer {owner}"})  # fmt: skip
            assert r.status_code < 300, r.text
            browser = qa.start_browser(exe, tmp, 0)
            p = qa.Page(qa.browser_port(tmp, browser))
            p.origin = base
            qa.login(p, base, owner)
            yield p
        finally:
            qa.stop(browser)
            qa.stop(hub)
            shutil.rmtree(tmp, ignore_errors=True)


def look(p: Any, size: tuple[int, int, bool], path: str, ready: str) -> None:
    p.size(*size)
    p.goto(p.origin + path, 1.0)
    qa.until(p, f"!!document.querySelector('{ready}')", ready)


def shot(p: Any, name: str) -> None:
    if folder := os.environ.get("BOARD_SHOTS"):
        p.pump(0.6)  # a scroll or a sheet still on its way
        data = p.send("Page.captureScreenshot", format="png")["data"]
        (Path(folder) / f"{name}.png").write_bytes(base64.b64decode(data))


@pytest.mark.parametrize("size", SIZES, ids=["phone", "wide"])
def test_every_name_in_the_tree_is_whole(page: Any, size: tuple[int, int, bool]) -> None:
    look(page, size, "/dashboard/agents/teams/sh", ".t-map .tt-node b")
    page.js("document.querySelector('.t-map').scrollIntoView({block: 'start', behavior: 'instant'}); 1")  # fmt: skip
    shot(page, f"tree-{size[0]}")
    assert page.js("document.querySelectorAll('.t-map .tt-node').length") == 3
    assert page.js("document.documentElement.scrollWidth") <= size[0]
    assert page.js(CUT) == [] and page.js(OUT) == 0
    if not size[2]:  # wide: the two reports stand side by side, as before
        assert page.js("new Set([...document.querySelectorAll('.t-map .tt-node')].map(n => n.style.top)).size") == 2  # fmt: skip
    assert not page.problems, page.problems


def test_the_members_menu_is_big_enough_for_a_finger(page: Any) -> None:
    look(page, SIZES[0], "/dashboard/agents/teams/sh", ".t-map .t-more")
    small = page.js(
        "[...document.querySelectorAll('.t-map .t-more')].map(b => b.getBoundingClientRect()).filter(r => r.width < 44 || r.height < 44).length"
    )
    assert small == 0
    page.click(".t-map .t-more")
    qa.until(page, "!!document.querySelector('.t-menu')", "its menu")


@pytest.mark.parametrize("size", SIZES, ids=["phone", "wide"])
def test_the_ask_bar_gives_the_text_its_room(page: Any, size: tuple[int, int, bool]) -> None:
    look(page, size, "/dashboard/work", ".top-ask textarea")
    if size[2]:
        page.click("[data-qa=ask-open]")
        qa.until(page, "!!document.querySelector('.top-ask.open textarea')", "the sheet")
    wide = page.js("document.querySelector('.top-ask textarea').getBoundingClientRect().width")
    shot(page, f"ask-{size[0]}")
    assert wide >= (300 if size[2] else 150), wide
    assert not page.problems, page.problems


@pytest.mark.parametrize("size", SIZES, ids=["phone", "wide"])
def test_what_a_tick_gives_stands_under_its_own_box(page: Any, size: tuple[int, int, bool]) -> None:
    look(page, size, "/dashboard/security", "#oauth-panel input[name=scope]")
    page.js("document.querySelector('#oauth-panel input[name=scope]').scrollIntoView({block: 'center'}); 1")  # fmt: skip
    shot(page, f"approve-{size[0]}")
    got = page.js(
        """[...document.querySelectorAll('#oauth-panel label')].filter(l => l.querySelector('input[name=scope]') && l.querySelector('.muted'))
        .map(l => { const box = l.querySelector('input').getBoundingClientRect(), said = l.querySelector('.muted').getBoundingClientRect(),
        next = l.nextElementSibling.getBoundingClientRect();
        return [said.left >= box.right, said.top >= box.bottom - 4, next.top - said.bottom]; })"""
    )
    assert len(got) == 2 and all(right and below and gap >= 6 for right, below, gap in got), got
    assert not page.problems, page.problems
