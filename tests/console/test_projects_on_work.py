"""NIGHT-1 item 37: the projects are on Work, not on Home; Home keeps New project and New task, which open on Work."""

from __future__ import annotations

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.projects import service as projects
from tests.console.test_board_settings import put
from tests.console.test_console import login

pytestmark = pytest.mark.asyncio
HIM = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")


async def a_project(hub) -> None:
    await projects.create(hub.db, hub.app.state, HIM, name="Zebra launch")


async def test_projects_are_on_work_and_home_keeps_the_way_to_start_one(hub):
    await put(hub, "board_mode", "on")
    c = await login(hub)
    await a_project(hub)
    home = (await c.get("/dashboard")).text
    assert 'aria-label="Projects"' not in home
    assert 'data-go-drawer="/dashboard/home-next/project/new"' in home and 'id="go-newt"' in home
    work = (await c.get("/dashboard/work")).text
    assert 'aria-label="Projects"' in work and "Zebra launch" in work and 'data-part="work"' in work
    assert 'aria-label="Decision board"' not in work  # only the projects moved
    # a redraw asked by each page draws that page's parts
    for part, has in (("work", True), ("", False)):
        body = (await c.get("/dashboard/home-next/body", headers={"HX-Request": "true", "X-Home-Part": part})).text  # fmt: skip
        assert ('aria-label="Projects"' in body) is has and ('aria-label="Decision board"' in body) is not has  # fmt: skip


async def test_with_the_new_menu_off_work_is_as_it_was(hub):
    c = await login(hub)
    work = (await c.get("/dashboard/work")).text
    assert 'data-qa="work-asdir"' not in work and 'id="drows"' in work
