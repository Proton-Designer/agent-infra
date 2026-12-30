"""Board > Settings, "Choose chats" (hub/sources/chats.py): his session only, one press each, names and numbers from outside
escaped, and the page says what to do when the hub may not read Messages. A made-up chat.db."""

from __future__ import annotations

import os
import re
import sqlite3
import sys
from dataclasses import replace

import pytest

from hub.sources import imessage
from tests.console.test_board_settings import (  # noqa: F401  fixtures
    DO,
    HX,
    c,
    googles,
    page,
    press,
    put,
    row,
    said,
    source,
)
from tests.sources.chatdb import ChatDB

CREW, EVIL, ONE = "iMessage;+;chat1", "iMessage;+;chat2", "iMessage;-;+15550100009"
PYTHON = os.path.realpath(sys.executable)
NASTY = "<img src=x onerror=alert(1)>\"'><script>x</script>"


@pytest.fixture
async def mac(hub, tmp_path, c) -> ChatDB:  # noqa: F811
    made = ChatDB(tmp_path / "chat.db")
    made.chat(CREW, "+15550100001", "bo@example.test", name="Crew")
    made.chat(EVIL, "<b>@example.test", "+15550100002", name=NASTY)
    made.chat(ONE, "+15550100009")
    board = hub.app.state.board
    board.collect = replace(board.collect, imessage_db=str(made.path))
    return made


def ticks(text: str) -> dict[str, str]:
    """The name of every chat listed, and whether it is ticked."""
    found = re.findall(r'role="checkbox" aria-checked="(\w+)" aria-label="Read ([^"]+)"', text)
    return {name: on for on, name in found}


async def test_opening_the_page_opens_nothing(c, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(imessage, "_opened", lambda path: pytest.fail("opened"))
    assert "Choose chats" in row(await page(c), "imessage")


async def test_choose_search_connect_and_untick(hub, c, mac):  # noqa: F811
    text = await press(c, "chats")
    assert (
        len(ticks(text)) == 3 and set(ticks(text).values()) == {"false"} and "Crew" in ticks(text)
    )
    assert "<img src=x" not in text and "<script" not in text and "&lt;img src=x" in text
    assert text.index("Group chats</h4>") < text.index("<summary>One-to-one chats</summary>")
    assert 'data-qa="chats-ones">' in text  # closed
    assert "Connect iMessage" not in text and await source(hub, "imessage") is None

    text = await press(c, "chat", chat_id=CREW, to="on", q="")
    assert said(text) == ("chats", "Chosen. It is read from now on: nothing older.")
    assert ticks(text)["Crew"] == "true" and "Connect iMessage group chats" in text
    assert await source(hub, "imessage") == "off"
    assert "1 chat chosen." in row(await page(c), "imessage")

    assert said(await press(c, "connect", source_id="imessage"))[1].startswith("Connected")
    assert await source(hub, "imessage") == "on"
    after = await page(c)
    assert "Disconnect iMessage group chats" in after and "Choose chats" in after

    found = await press(c, "chats", q="0100009")
    assert list(ticks(found)) == ["+15550100009"] and 'data-qa="chats-ones" open>' in found
    assert "Nothing goes by that." in found

    done = await press(c, "chat", chat_id=CREW, to="off", q="")
    assert said(done)[1].startswith("No chat is chosen: disconnected")
    assert await source(hub, "imessage") == "off"
    assert await hub.db.fetchall("SELECT * FROM source_chats") == []


async def test_disconnect_offers_to_delete_the_ticks(hub, c, mac):  # noqa: F811
    await press(c, "chat", chat_id=CREW, to="on")
    await press(c, "connect", source_id="imessage")
    offer = await press(c, "disconnect", source_id="imessage")
    assert "Also delete what was stored from iMessage group chats?" in offer
    ct = re.search(r'name="ct" value="([^"]+)"', offer)
    assert ct
    await press(c, "forget", source_id="imessage", ct=ct[1])
    assert await hub.db.fetchall("SELECT * FROM source_chats") == []


async def test_a_bad_press_changes_nothing(hub, c, mac):  # noqa: F811
    assert "that chat is not there" in said(await press(c, "chat", chat_id="x' OR 1=1", to="on"))[1]
    assert (
        await c.post(DO + "chat", data={"chat_id": CREW, "to": "all"}, headers=HX)
    ).status_code == 400
    assert (
        await c.post(DO + "chat", data={"chat_id": "x" * 500, "to": "on"}, headers=HX)
    ).status_code == 422
    assert await hub.db.fetchall("SELECT * FROM source_chats") == []
    log = await hub.db.fetchall("SELECT target, detail FROM audit_log")
    assert "1555" not in str([tuple(r) for r in log])


async def test_without_full_disk_access_the_page_says_what_to_do(hub, c, mac, monkeypatch):  # noqa: F811
    await press(c, "chat", chat_id=CREW, to="on")

    def refuse(*a: object, **k: object):
        e = sqlite3.OperationalError("authorization denied")
        e.sqlite_errorname = "SQLITE_AUTH"
        raise e

    monkeypatch.setattr(sqlite3, "connect", _only(str(mac.path), refuse))
    text = await press(c, "chats")
    assert "System Settings &gt; Privacy &amp; Security &gt; Full Disk Access" in text
    assert PYTHON in text
    assert ticks(text) == {"Crew": "true"}  # by its stored name: it can still be unticked
    assert "authorization denied" not in text
    await press(c, "connect", source_id="imessage")
    assert "may not read Messages" in row(await page(c), "imessage")
    assert await imessage.last_code(hub.db) == "no_access"
    assert "cannot be read" in said(await press(c, "chat", chat_id=EVIL, to="on"))[1]
    assert said(await press(c, "chat", chat_id=CREW, to="off"))[1].startswith("No chat is chosen")


def _only(path: str, refuse):
    real = sqlite3.connect

    def connect(database, *a, **k):
        return refuse() if path in str(database) else real(database, *a, **k)

    return connect
