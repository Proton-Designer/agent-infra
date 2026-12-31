"""NIGHT-7, item 3: a conversation can be read back to its first message, a found message opens where it stands, everything can be
read at once."""

from __future__ import annotations

import re

import pytest

from hub.console import channels, chat, search
from tests.console.test_console import HX, client, login
from tests.delivery.conftest import add_message

pytestmark = pytest.mark.asyncio

ROOM = "room-general"


async def talk(hub, n: int, word: str = "line") -> list[str]:
    await hub.make("w1")
    return [(await add_message(hub, "w1", body=f"{word} {i:03d}"))[0] for i in range(n)]


def said(html: str) -> list[str]:
    return re.findall(r'<div class="mtext">(\w+ \d{3})', html)


async def test_a_conversation_can_be_read_back_to_its_first_message(hub):
    await talk(hub, 120)
    c = await login(hub)
    page = (await c.get(f"/dashboard/chat/pane/{ROOM}")).text
    got, more = said(page), 'data-more="before"' in page
    assert got == [f"line {i:03d}" for i in range(70, 120)] and more
    while more:
        first = re.findall(r'data-seq="(\d+)"', page)[0]
        page = (await c.get(f"/dashboard/chat/more/{ROOM}?before={first}")).text
        got, more = said(page) + got, 'data-older="1"' in page
    assert got == [f"line {i:03d}" for i in range(120)]


async def test_a_found_message_opens_where_it_stands_and_reading_on_reaches_the_newest(hub):
    ids = await talk(hub, 120)
    c = await login(hub)
    [hit] = await search.said(hub.db, "ayman", "line 030", 6)
    assert hit["href"] == f"/dashboard/channels/{ROOM}?m={ids[30]}"
    page = (await c.get(hit["href"])).text
    assert f'data-at="{ids[30]}"' in page and "data-past" in page and 'data-more="after"' in page
    got = said(page.split('id="cpane"')[1])
    assert got[0] == "line 015" and "line 030" in got
    last = re.findall(r'data-seq="(\d+)"', page)[-1]
    rest = (await c.get(f"/dashboard/chat/more/{ROOM}?after={last}")).text
    assert said(rest)[0] == f"line {int(got[-1][5:]) + 1:03d}"
    near = (await c.get(f"/dashboard/chat/pane/{ROOM}?m={ids[119]}")).text
    assert (
        "data-past" not in near and said(near)[-1] == "line 119"
    )  # near the end it is simply the live conversation
    gone = (await c.get(f"/dashboard/chat/pane/{ROOM}?m=nothing")).text
    assert 'data-at="' not in gone and said(gone)[-1] == "line 119"


async def test_the_words_found_are_in_sight_and_escaped(hub):
    await hub.make("w1")
    await add_message(hub, "w1", body="far " * 80 + "<b>pineapple</b> pizza")
    c = await login(hub)
    html = (await c.get("/dashboard/chat/find?q=pineapple")).text
    assert "pineapple" in html and "<b>pineapple" not in html and "In messages" in html
    assert "ch-row" not in (await c.get("/dashboard/chat/find?q=pi")).text
    assert "ch-row" not in (await c.get("/dashboard/chat/find?q=%22%29%28*")).text


async def test_the_line_above_what_is_new(hub):
    ids = await talk(hub, 5)
    room = await channels.room_detail(hub.db, ROOM, "ayman")
    assert room and room["first_new"] == ids[0]
    await chat.pane(hub.db, "ayman", ROOM, None)  # read
    await add_message(hub, "ayman", body="mine")
    assert (await channels.room_detail(hub.db, ROOM, "ayman") or {})["first_new"] == ""
    new, _ = await add_message(hub, "w1", body="after")
    c = await login(hub)
    page = (await c.get(f"/dashboard/chat/pane/{ROOM}")).text
    assert page.index("New messages") < page.index(new) and page.index("mine") < page.index("New messages")  # fmt: skip
    assert "New messages" not in (await c.get(f"/dashboard/chat/pane/{ROOM}")).text


async def test_a_reply_names_what_it_answers_however_old_that_is(hub):
    ids = await talk(hub, 60)
    new, _ = await add_message(hub, "w1", body="an answer")
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET thread_root=? WHERE id=?", (ids[0], new))
    part = await channels.stretch(hub.db, ROOM)
    assert ids[0] not in [m["id"] for m in part["messages"]]
    assert part["messages"][-1]["reply_to"] == {"from": "w1", "snippet": "line 000"}


async def test_mark_all_as_read(hub):
    await talk(hub, 3)
    c = await login(hub)
    assert (await c.post("/dashboard/chat/read-all")).status_code == 403  # CSRF
    assert (await client(hub.app).post("/dashboard/chat/read-all", headers=HX)).status_code in (401, 403)  # fmt: skip
    assert (await chat.chat_view(hub.db, "ayman"))["unread"] > 0
    assert (await c.post("/dashboard/chat/read-all", headers=HX)).status_code == 204
    assert (await chat.chat_view(hub.db, "ayman"))["unread"] == 0
    assert await chat.read_all(hub.db, "ayman") == 0


async def test_only_he_reads_it(hub):
    await talk(hub, 3)
    out = client(hub.app)
    for url in (f"/dashboard/chat/more/{ROOM}", "/dashboard/chat/find?q=line"):
        assert (await out.get(url)).status_code in (303, 401, 403), url
    assert (await (await login(hub)).get("/dashboard/chat/more/nope")).status_code == 404
