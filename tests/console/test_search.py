"""NIGHT-1 item 25: one search, in the top bar, over everything the hub holds by name."""

from __future__ import annotations

import pytest

from tests.console.test_console import client, login

pytestmark = pytest.mark.asyncio


async def ask(c, q: str) -> dict[str, list[dict]]:
    r = await c.get("/dashboard/search.json", params={"q": q})
    assert r.status_code == 200
    out: dict[str, list[dict]] = {}
    for h in r.json()["hits"]:
        out.setdefault(h["kind"], []).append(h)
    return out


async def test_there_is_one_search_button_and_it_is_the_top_one(hub):
    c = await login(hub)
    page = (await c.get("/dashboard")).text
    assert page.count('data-act="palette"') == 1
    assert 'class="cmdk" data-act="palette"' in page and "os-search.js" in page


async def test_names_are_found_grouped_and_each_opens_its_own_place(hub):
    await hub.make("cc-zebra-dev")
    c = await login(hub)
    at = "2026-01-01T00:00:00Z"
    async with hub.db.write() as w:
        await w.execute("INSERT INTO teams(id, name, color, kind, host, home_dir, status, policies, created_by, created_at, updated_at) VALUES ('zteam', 'Zebra team', 'teal', 'claude_code', 'mini', '/x', 'stopped', '{}', 'ayman', ?, ?)", (at, at))  # fmt: skip
        await w.execute("INSERT INTO goals(id, title, owner_id, status, created_at, updated_at) VALUES ('g1', 'Zebra launch', 'ayman', 'active', ?, ?)", (at, at))  # fmt: skip
    got = await ask(c, "zebra")
    assert [h["label"] for h in got["Teams"]] == ["Zebra team"]
    assert got["Teams"][0]["href"] == "/dashboard/agents/teams/zteam"
    assert got["Agents"][0]["href"] == "/dashboard/dm/cc-zebra-dev"
    assert got["Projects"][0]["drawer"] == "/dashboard/work/directives/g1"
    assert await ask(c, "") == {} and await ask(c, "nothing-like-this") == {}
    assert await ask(c, "%") == {}  # a sign he typed, not "everything"


async def test_messages_are_found_by_their_words_and_odd_input_is_harmless(hub):
    c = await login(hub)
    async with hub.db.write() as w:
        await w.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('m1', 'room-general', 'ayman', 'text', 'the quarterly zeppelin report is ready', '2026-01-01T00:00:00Z')")  # fmt: skip
    for q in ("zeppelin rep", 'zeppelin" OR "x', "NEAR(", "*", "a:b"):
        await ask(c, q)
    got = await ask(c, "zeppelin rep")
    assert got["Messages"][0]["href"] == "/dashboard/channels/room-general?m=m1"


async def test_one_wrong_letter_is_forgiven(hub):
    c = await login(hub)
    async with hub.db.write() as w:
        await w.execute("INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('m2', 'room-general', 'ayman', 'text', 'the runbook is in the folder', '2026-01-01T00:00:00Z')")  # fmt: skip
    for q in ("runbok", "runbuok", "runbaok"):
        assert (await ask(c, q))["Messages"][0][
            "href"
        ] == "/dashboard/channels/room-general?m=m2", q
    assert await ask(c, "zzzzzz") == {}


async def test_search_is_the_owners_only(hub):
    for path in ("/dashboard/search.json?q=a", "/dashboard/search/notes.json?q=abc"):
        r = await client(hub.app).get(path)
        assert r.status_code in (302, 303, 401, 403), path
