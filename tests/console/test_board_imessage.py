"""Board > Settings, "Choose chats" (hub/sources/chats.py): his session only, one press each, names and numbers from outside
escaped, and the page says what to do when the Messages reader may not read Messages or is not there. The real reader on a
made-up chat.db."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from hub.sources import imessage
from hub.sources.base import SourceError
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
from tests.sources.reader import Places, Reader, fresh

CREW, EVIL, ONE = "iMessage;+;chat1", "iMessage;+;chat2", "iMessage;-;+15550100009"
BIN = "/Library/agent-infra-messages/messages-reader"
NASTY = "<img src=x onerror=alert(1)>\"'><script>x</script>"


@pytest.fixture
def running() -> Iterator[Reader]:
    reader = Reader(fresh())
    assert reader.listening, reader.first
    yield reader
    reader.stop()


@pytest.fixture
def places(running: Reader) -> Places:
    return running.places


@pytest.fixture
async def mac(hub, places, c) -> ChatDB:  # noqa: F811
    places.allow()  # as installed: a list, and nothing on it
    made = ChatDB(places.db)
    made.chat(CREW, "+15550100001", "bo@example.test", name="Crew")
    made.chat(EVIL, "<b>@example.test", "+15550100002", name=NASTY)
    made.chat(ONE, "+15550100009")
    board = hub.app.state.board
    board.collect = replace(
        board.collect, messages_reader=str(places.folder), messages_wish=str(places.wish)
    )
    return made


def ticks(text: str) -> dict[str, str]:
    """The name of every chat listed, and whether it is ticked."""
    found = re.findall(r'role="checkbox" aria-checked="(\w+)" aria-label="Read ([^"]+)"', text)
    return {name: on for on, name in found}


async def test_opening_the_page_opens_nothing(c, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(imessage, "_ask", lambda *a: pytest.fail("asked"))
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
    assert said(text) == (
        "chats",
        "Chosen. It is read once you run the command below: nothing older than that.",
    )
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

    async def refuse(folder: str, request: str):
        raise SourceError("signed_out", "no_access")  # what the reader's "no_access" becomes

    monkeypatch.setattr(imessage, "_ask", refuse)
    text = await press(c, "chats")
    assert "System Settings &gt; Privacy &amp; Security &gt; Full Disk Access" in text
    assert (
        BIN in text
        and "Nothing else gets it" in text
        and "python" not in text.lower().split(BIN)[0][-600:]
    )
    assert ticks(text) == {"Crew": "true"}  # by its stored name: it can still be unticked
    await press(c, "connect", source_id="imessage")
    assert "may not read Messages" in row(await page(c), "imessage")
    assert await imessage.last_code(hub.db) == "no_access"
    assert "cannot be read" in said(await press(c, "chat", chat_id=EVIL, to="on"))[1]
    assert said(await press(c, "chat", chat_id=CREW, to="off"))[1].startswith("No chat is chosen")


async def test_a_reader_that_is_not_running_is_said(hub, c, mac, running):  # noqa: F811
    await press(c, "chat", chat_id=CREW, to="on")
    await press(c, "connect", source_id="imessage")
    running.stop()
    text = await press(c, "chats")
    assert "The Messages reader on the Mac Mini is not running." in text and ticks(text) == {
        "Crew": "true"
    }
    assert "is not running" in row(await page(c), "imessage")
    assert await imessage.last_code(hub.db) == "no_reader"
    assert "cannot be read" in said(await press(c, "chat", chat_id=EVIL, to="on"))[1]


async def test_an_older_reader_is_said_and_still_used(hub, c, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(imessage, "READER_VERSION", imessage.READER_VERSION + 1)
    text = await press(c, "chats")
    assert "older than the hub expects" in text and len(ticks(text)) == 3
    await press(c, "chat", chat_id=CREW, to="on")
    await press(c, "connect", source_id="imessage")
    assert "older than the hub expects" in row(await page(c), "imessage")


async def test_the_page_writes_a_wish_and_says_what_to_run(hub, c, mac, places):  # noqa: F811
    places.allow()
    now = datetime.now(UTC)
    assert "allow-chats" not in await press(c, "chats")
    text = await press(c, "chat", chat_id=CREW, to="on")
    assert "Your choice waits for you: 1 to add." in text and "Not read yet" in text
    assert "sudo -k /Library/agent-infra-messages/allow-chats" in text
    await press(c, "connect", source_id="imessage")
    assert "waits for your command" in row(await page(c), "imessage")
    assert places.wish.read_text() == f"{CREW}\n" and places.allowed.read_text() == ""
    places.approve(now)
    text = await press(c, "chats")
    assert "waits for you" not in text and "Not read yet" not in text
    assert "waits for your command" not in row(await page(c), "imessage")

    await press(c, "chat", chat_id=ONE, to="on")
    text = await press(c, "chat", chat_id=CREW, to="off")
    assert "1 to add, 1 to remove" in text and "Still on the reader" in text
    places.folder.chmod(0o775)  # no longer root's alone
    text = await press(c, "chats")
    assert "no list that counts" in text
    assert "no list of chats that counts" in row(await page(c), "imessage")


async def test_the_page_says_what_other_programs_can_see(c, mac):  # noqa: F811
    text = await press(c, "chats")
    assert "can read the chats on the reader's list, and the names and numbers of all chats" in text
