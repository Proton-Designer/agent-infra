"""Board > Settings, "Choose chats" (hub/sources/chats.py): his session only, tick and Save, the Messages password for an
addition, names and numbers from outside escaped, the password kept nowhere, and the page says what to do when the Messages
reader may not read Messages, is not there, or the helper is missing. The real reader and helper on a made-up chat.db."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace

import pytest

from hub.sources import chats_helper, imessage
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
from tests.sources.reader import Helper, Places, Reader, fresh

CREW, EVIL, ONE = "iMessage;+;chat1", "iMessage;+;chat2", "iMessage;-;+15550100009"
BIN = "/Library/agent-infra-messages/messages-reader"
WORD = "correct horse battery"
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
def helper(places: Places) -> Iterator[Helper]:
    places.set_password(WORD)
    made = Helper(places)
    assert made.listening, made.first
    yield made
    made.stop()


@pytest.fixture
async def mac(hub, places, helper, c) -> ChatDB:  # noqa: F811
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
    found = re.findall(r'name="on" value="[^"]*"( checked)? aria-label="Read ([^"]+)"', text)
    return {name: "true" if on else "false" for on, name in found}


def shown(text: str) -> list[str]:
    return re.findall(r'name="shown" value="([^"]*)"', text)


def checked(text: str) -> list[str]:
    return re.findall(r'name="on" value="([^"]*)" checked', text)


async def save(
    c,  # noqa: F811
    *on: str,
    password: str = WORD,
    listed: tuple[str, ...] = (CREW, EVIL, ONE),
) -> str:
    return await press(c, "chats-save", shown=list(listed), on=list(on), password=password, q="")


async def stored(hub) -> set[str]:
    return {r["chat_id"] for r in await hub.db.fetchall("SELECT chat_id FROM source_chats")}


def allowed(places: Places) -> set[str]:
    return {x.partition(" ")[2] for x in places.allowed.read_text().splitlines()}


async def test_opening_the_page_opens_nothing(c, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(imessage, "_ask", lambda *a: pytest.fail("asked"))
    monkeypatch.setattr(chats_helper, "_ask", lambda *a: pytest.fail("asked"))
    assert "Choose chats" in row(await page(c), "imessage")


async def test_tick_save_password_and_it_is_done(hub, c, mac, places):  # noqa: F811
    text = await press(c, "chats")
    assert (
        len(ticks(text)) == 3 and set(ticks(text).values()) == {"false"} and "Crew" in ticks(text)
    )
    assert "<img src=x" not in text and "<script" not in text and "&lt;img src=x" in text
    assert text.index("Group chats</h3>") < text.index("One-to-one chats</h3>")
    assert 'data-qa="chats-ones" hidden>' in text  # behind its own button
    assert 'data-qa="chats-groups">' in text
    assert 'name="password"' in text and "sudo" not in text

    done = await save(c, CREW, EVIL)
    words = said(done)[1]
    assert (
        words.startswith("Added: ")
        and "Crew" in words
        and "<img src=x" in words
        and "Removed" not in words
    )
    assert "<img src=x" not in done and "sudo" not in done and WORD not in done
    assert allowed(places) == await stored(hub) == {CREW, EVIL}
    assert await source(hub, "imessage") == "on" and "Connected." in done
    assert places.wish.read_text().split() == sorted(
        [CREW, EVIL]
    )  # allow-chats, the fallback, would say the same

    words = said(await save(c, CREW, password=""))[1]  # fewer: no password
    assert words.startswith("Removed: ") and "<img src=x" in words and allowed(places) == {CREW}
    words = said(await save(c, password=""))[1]
    assert words == "Removed: “Crew”. No chat is chosen: disconnected."
    assert allowed(places) == await stored(hub) == set()
    assert await source(hub, "imessage") == "off"


async def test_a_wrong_password_changes_nothing_and_keeps_the_boxes(hub, c, mac, places):  # noqa: F811
    await save(c, CREW)
    for password, words in (
        ("", "type the Messages password"),
        ("nope nope", "not the Messages password"),
    ):
        text = await save(c, EVIL, password=password)
        assert words in said(text)[1] and said(text)[1].startswith("Nothing changed")
        assert ticks(text)["Crew"] == "false" and checked(text) == [EVIL]
        assert allowed(places) == await stored(hub) == {CREW}
        assert "nope nope" not in text
    await save(c, EVIL, password="nope nope")
    assert "has to wait 30 seconds" in said(await save(c, EVIL, password="nope nope"))[1]
    assert "too many wrong passwords" in said(await save(c, EVIL))[1]


async def test_the_password_is_in_no_log_and_no_database(
    hub,
    c,  # noqa: F811
    mac,
    helper,
    places,
    caplog,
):
    caplog.set_level("DEBUG")
    await save(c, CREW)
    await save(c, CREW, ONE, password="a wrong password")
    await press(
        c, "chats-password", old=WORD, new="the second password", again="the second password"
    )
    await press(c, "chats-password", old=WORD, new="the third password", again="not that one")
    words = (WORD, "a wrong password", "the second password", "the third password", "not that one")
    dump = []
    for table in await hub.db.fetchall("SELECT name FROM sqlite_master WHERE type='table'"):
        dump += [str(tuple(r)) for r in await hub.db.fetchall(f'SELECT * FROM "{table["name"]}"')]  # noqa: S608
    everything = "\n".join(dump) + caplog.text + "".join(str(r.__dict__) for r in caplog.records)
    everything += helper.stop() + places.password.read_text()
    assert "board.chats_save" in everything and "board.chats_password" in everything
    for word in words:
        assert word not in everything


async def test_the_password_is_changed_in_the_console(hub, c, mac):  # noqa: F811
    again = {"new": "the second password", "again": "the second password"}
    assert (
        "not the Messages password"
        in said(await press(c, "chats-password", old="nope nope", **again))[1]
    )
    assert (
        "not the same"
        in said(await press(c, "chats-password", old=WORD, new="aaaaaaaa", again="bbbbbbbb"))[1]
    )
    assert (
        "needs 8 to 128"
        in said(await press(c, "chats-password", old=WORD, new="tiny", again="tiny"))[1]
    )
    assert (
        said(await press(c, "chats-password", old=WORD, **again))[1]
        == "The Messages password is changed."
    )
    assert "Added" in said(await save(c, CREW, password="the second password"))[1]


async def test_search_keeps_what_is_not_saved_yet(hub, c, mac, places):  # noqa: F811
    await save(c, ONE)
    found = await press(
        c, "chats", q="Crew", shown=[CREW, EVIL, ONE], on=[CREW]
    )  # Crew on, ONE off
    assert ticks(found) == {"Crew": "true", "+15550100009": "false"} or ticks(found) == {
        "Crew": "true"
    }
    assert allowed(places) == {ONE}  # a search saves nothing
    done = await press(
        c, "chats-save", shown=shown(found), on=checked(found), password=WORD, q="Crew"
    )
    assert said(done)[1].startswith("Added: “Crew”.") and "Removed: " in said(done)[1]
    assert allowed(places) == await stored(hub) == {CREW}


async def test_disconnect_offers_to_delete_the_ticks(hub, c, mac, places):  # noqa: F811
    await save(c, CREW)
    offer = await press(c, "disconnect", source_id="imessage")
    assert "Also delete what was stored from iMessage group chats?" in offer
    assert allowed(places) == {CREW}  # disconnected, it can be connected again
    ct = re.search(r'name="ct" value="([^"]+)"', offer)
    assert ct
    await press(c, "forget", source_id="imessage", ct=ct[1])
    assert await stored(hub) == set() and allowed(places) == set()


async def test_a_bad_press_changes_nothing(hub, c, mac, places):  # noqa: F811
    text = await press(c, "chats-save", shown=["x' OR 1=1"], on=["x' OR 1=1"], password=WORD)
    assert "Not in Messages, left out: 1." in said(text)[1]
    r = await c.post(DO + "chats-save", data={"shown": ["x" * 500], "on": []}, headers=HX)
    assert r.status_code == 400
    r = await c.post(DO + "chats-save", data={"on": [CREW], "password": WORD})  # not from the page
    assert r.status_code == 403
    assert "could not be passed on" in said(await save(c, CREW, password=f"{WORD}\n{ONE}"))[1]
    assert await stored(hub) == set() and allowed(places) == set()
    log = await hub.db.fetchall("SELECT target, detail FROM audit_log")
    assert "1555" not in str([tuple(r) for r in log])


async def test_without_the_helper_one_command_is_shown(hub, c, mac, helper, places):  # noqa: F811
    await save(c, CREW)
    helper.stop()
    places.helper.unlink()
    text = await press(c, "chats")
    assert chats_helper.install_command().replace("&", "&amp;").split("'")[0] in text
    assert text.count('class="n-cmd"') == 1 and chats_helper.INSTALL_SHA256 in text
    assert 'name="password"' not in text and 'name="on"' not in text
    assert "does not answer" in said(await save(c, CREW, ONE))[1]
    assert allowed(places) == await stored(hub) == {CREW}


async def test_a_helper_answering_rubbish_changes_nothing(hub, c, mac, monkeypatch):  # noqa: F811
    async def rubbish(folder: str, request: bytes) -> list[str]:
        raise chats_helper.HelperError("rubbish")

    monkeypatch.setattr(chats_helper, "_ask", rubbish)
    assert "something else than it should" in said(await save(c, CREW))[1]
    assert await stored(hub) == set()


async def test_without_full_disk_access_the_page_says_what_to_do(hub, c, mac, monkeypatch):  # noqa: F811
    await save(c, CREW)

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
    assert "may not read Messages" in row(await page(c), "imessage")
    assert await imessage.last_code(hub.db) == "no_access"
    assert "No chat is chosen" in said(await save(c, password="", listed=(CREW,)))[1]


async def test_a_reader_that_is_not_running_is_said(hub, c, mac, running):  # noqa: F811
    await save(c, CREW)
    running.stop()
    text = await press(c, "chats")
    assert "The Messages reader on the Mac Mini is not running." in text and ticks(text) == {
        "Crew": "true"
    }
    assert "is not running" in row(await page(c), "imessage")
    assert await imessage.last_code(hub.db) == "no_reader"
    assert "could not be asked" in said(await save(c, CREW, EVIL))[1]


async def test_an_older_reader_is_said_and_still_used(hub, c, mac, monkeypatch):  # noqa: F811
    monkeypatch.setattr(imessage, "READER_VERSION", imessage.READER_VERSION + 1)
    text = await press(c, "chats")
    assert "older than the hub expects" in text and len(ticks(text)) == 3
    await save(c, CREW)
    assert "older than the hub expects" in row(await page(c), "imessage")


async def test_a_list_that_differs_is_said_and_save_brings_it_into_line(hub, c, mac, places):  # noqa: F811
    await save(c, CREW)
    places.allow()  # the reader's list lost it
    text = await press(c, "chats")
    assert "differs from what is ticked" in text and "Not read yet: Save adds it." in text
    assert "differs from your choice" in row(await page(c), "imessage")
    assert "Added: “Crew”." == said(await save(c, CREW))[1]
    places.allow(f"5 {CREW}", f"5 {ONE}")
    assert "Still on the reader" in await press(c, "chats")
    assert said(await save(c, CREW, password=""))[1].startswith("Removed: ")
    places.folder.chmod(0o775)  # no longer root's alone
    assert "no list that counts" in await press(c, "chats")
    assert "no list of chats that counts" in row(await page(c), "imessage")


async def test_the_page_says_what_other_programs_can_see(c, mac):  # noqa: F811
    text = await press(c, "chats")
    assert "can read the chats on the reader's list, and the names and numbers of all chats" in text


async def test_a_long_list_scrolls_and_his_chats_come_first(hub, c, mac):  # noqa: F811
    for n in range(20):
        mac.chat(f"iMessage;+;more{n}", "+15550100003", "+15550100004", name=f"Group {n}")
    first = await press(c, "chats", q="")
    box = first.split('<div class="n-scroll" id="chats-list"')[1].split('id="chats-foot"')[0]
    assert (
        box.count('data-qa="chat-row"') == first.count('data-qa="chat-row"') == 23
    )  # all of them in it
    last = [i for i in shown(first) if i.startswith("iMessage;+;")][-1]
    await save(c, last, listed=tuple(shown(first)))
    assert shown(await press(c, "chats", q=""))[0] == last


async def test_a_wrong_password_is_said_at_the_button_with_the_ticks_kept(c, mac):  # noqa: F811
    text = await save(c, CREW, password="nope nope")
    note, bar, rows = (text.index(x) for x in ('data-at="chats"', 'data-qa="chats-savebar"', 'data-qa="chat-row"'))  # fmt: skip
    assert rows < note < bar and text.count('data-at="chats"') == 1
    assert "autofocus" in text[bar:] and checked(text) == [CREW]
    text = await press(c, "chats-password", old="nope nope", new=WORD + "2", again=WORD + "2")
    assert re.search(r'data-qa="chats-change" open.*data-at="chats-password"', text, re.S)
