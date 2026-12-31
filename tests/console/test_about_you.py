"""NIGHT item 26, About you: one thing agents know is changed or removed where it stands and can be undone; a name on a list is
added or removed without retyping the list."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.facts import service as facts
from tests.console.test_board_settings import put
from tests.console.test_console import HX, login

pytestmark = pytest.mark.asyncio
HIM = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "console")


async def press(c, what: str, **data) -> str:
    r = await c.post("/dashboard/board-do/" + what, data=data, headers=HX)
    assert r.status_code == 200, r.text
    assert 'id="board-root"' in r.text and "style=" not in r.text and "<script" not in r.text
    return r.text


async def test_a_thing_is_changed_removed_and_brought_back_where_it_stands(hub):
    await put(hub, "board_mode", "on")
    await put(hub, facts.MODE_KEY, "on")
    cfg = facts.Config(mode="on", tz="America/Chicago")
    await facts.add_subject(hub.db, HIM, "Blue Kite", "venture", [], datetime.now(UTC))
    out = await facts.remember(hub.db, HIM, facts.Remember("Blue Kite", "status", "live", facts.Category.VENTURE), datetime.now(UTC), cfg)  # fmt: skip
    assert out.result == "saved", out
    c = await login(hub)
    page = (await c.get("/dashboard/board/about")).text
    assert "Blue Kite is live." in page and 'aria-label="Remove: Blue Kite is live."' in page
    said = await press(
        c, "fact", subject="Blue Kite", attribute="status", to="change", value="paused", at="fact-0"
    )
    assert "Blue Kite is paused." in said and 'data-at="fact-0"' in said
    said = await press(c, "fact", subject="Blue Kite", attribute="status", to="remove")
    assert 'data-qa="board-known"' not in said and "Removed. Undo it under Saved lately." in said
    change = said.split('name="change_id" value="')[1].split('"')[0]
    assert "Blue Kite is paused." in await press(c, "undo", change_id=change)
    assert "no longer there" in await press(
        c, "fact", subject="Nobody", attribute="status", to="remove"
    )


async def test_a_name_is_added_and_removed_without_retyping_the_list(hub):
    await put(hub, "board_mode", "on")
    c = await login(hub)
    await press(c, "list", name="named", entries="dana@kite.example", add="lee@kite.example")
    page = (await c.get("/dashboard/board/about")).text
    assert (
        'aria-label="Remove dana@kite.example"' in page
        and 'aria-label="Remove lee@kite.example"' in page
    )
    said = await press(
        c, "list", name="named", entries="lee@kite.example"
    )  # what Dana's Remove sends
    assert (
        'aria-label="Remove lee@kite.example"' in said
        and 'aria-label="Remove dana@kite.example"' not in said
    )
    said = await press(c, "list", name="named", entries="lee@kite.example", add="not an address")
    assert (
        "is not a mail address" in said and 'value="not an address"' in said
    )  # what was typed stays
