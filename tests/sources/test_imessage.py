"""iMessage as a source (hub/sources/imessage.py, chats.py): through the real Messages reader on a made-up chat.db built by
tests/sources/chatdb.py, and against a socket that lies."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import random
import shutil
import tempfile
import traceback
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from hub.auth.deps import AuthContext
from hub.collectors.loop import Collectors
from hub.rooms.errors import HubError
from hub.sources import chats, chats_helper, imessage, queue, service
from hub.sources.base import Message, SourceError
from tests.collectors.conftest import MARK
from tests.sources.chatdb import ChatDB, archived
from tests.sources.conftest import AGENT, HIM, MIN, SEC, Town
from tests.sources.reader import Places, Reader, fresh

CREW = "iMessage;+;chat1001"
OTHER = "iMessage;+;chat2002"
ONE = "iMessage;-;+15550100009"
ID = "imessage"
NAME = "imessage:imessage"


@pytest.fixture
def running() -> Iterator[Reader]:
    """The Messages reader, built and started, on an empty made-up home folder."""
    reader = Reader(fresh())
    assert reader.listening, reader.first
    yield reader
    reader.stop()


@pytest.fixture
def places(running: Reader) -> Places:
    return running.places


def make(town: Town, places: Places, *, older: bool = False) -> ChatDB:
    mac = ChatDB(places.db, older=older)
    point(town, places.folder)
    mac.chat(CREW, "+15550100001", "bo@example.test", name="Crew")
    mac.chat(OTHER, "+15550100002", "+15550100003", name="Other people")
    mac.chat(ONE, "+15550100009")
    return mac


def point(town: Town, folder: Path) -> None:
    wish = Places(folder.parents[1]).wish if folder.name == "agent-infra-messages" else folder / "w"
    town.cfg = replace(town.cfg, messages_reader=str(folder), messages_wish=str(wish))
    town.collectors.cfg = town.cfg


async def choose(town: Town, chat_id: str, on: bool, ctx: AuthContext | None = None) -> str:
    """One box changed and saved. The stand-in for chats-helper leaves the reader's list alone (tests/sources/test_chats_helper.py
    has the real one), so that a tick and the list can differ here."""

    async def stand_in(folder: str, password: str, ids: list[str]) -> chats_helper.Changed:
        return chats_helper.Changed([], [], [])

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(chats_helper, "set_list", stand_in)
        said = await chats.save(
            town.db, ctx or HIM, town.cfg, {chat_id}, {chat_id} if on else set(), "", town.now
        )
    if "disconnected" in said:
        return "disconnected"
    return "ticked" if on else "unticked"


async def tick(town: Town, *ids: str, on: bool = True) -> list[str]:
    """Ticked and saved, and the reader's list the same."""
    did = [await choose(town, i, on) for i in ids]
    folder = Path(town.cfg.messages_reader)
    if folder.name == "agent-infra-messages":
        Places(folder.parents[1]).approve(town.now)
    return did


async def start(town: Town, *ids: str) -> None:
    """Ticked, connected, and the first pass behind it."""
    await tick(town, *(ids or (CREW,)))
    await town.connect(ID)
    await town.turn()
    town.now += MIN


async def fetch(town: Town) -> list[Message]:
    async with town.db.write() as c:
        got = await queue.take(c, town.now + timedelta(hours=1), MIN, MIN, 1000, "b")
        await c.execute("UPDATE sort_queue SET state='waiting', batch_id=NULL")
    source = await town.sources.build(town.db, ID)
    return await source.fetch(got)


async def cursor(town: Town) -> str | None:
    return await town.cursor(NAME)


@pytest.fixture(params=[False, True], ids=["newer", "older"])
def older(request) -> bool:
    return request.param


# ---- the text of a newer message
@pytest.mark.parametrize(
    "text",
    ["hi", "a" * 127, "b" * 128, "c" * 300, "d" * 32_767, "e" * 32_768, "f" * 1_000_000,
     "h\u00e9 \U0001f600 \u05e9\u05dc\u05d5\u05dd \u202e x\x00y", "", "NSString \x84\x01+ \x86"],
)  # fmt: skip
@pytest.mark.parametrize("mutable", [False, True])
def test_the_string_inside_attributed_body(text, mutable):
    assert imessage.body_text(archived(text, mutable)) == text


def test_garbage_gives_nothing_and_never_raises():
    rng = random.Random(7)
    good = archived("hello there " * 30)
    for n in range(len(good)):  # cut off anywhere
        got = imessage.body_text(good[:n])
        assert got is None or got == "hello there " * 30
    for _ in range(5000):
        bad = bytearray(good)
        for _ in range(rng.randint(1, 12)):
            bad[rng.randrange(len(bad))] = rng.randrange(256)
        got = imessage.body_text(bytes(bad))
        assert got is None or isinstance(got, str)
        assert imessage.body_text(rng.randbytes(rng.randint(0, 200))) is None
    head = good[: good.index(b"\x84\x01+") + 3]
    for tail in (b"", b"\x81", b"\x81\x05", b"\x82\xff\xff\xff\xff", b"\x82\x01", b"\x83abc", b"\x05ab\x86",
                 b"\x02\xff\xfe\x86", b"\x02abX"):  # fmt: skip
        assert imessage.body_text(head + tail) is None, tail
    for other in (
        None,
        "text",
        5,
        b"\x04\x0btypedstream" + good[13:],
        b"x" * (imessage.MAX_BLOB + 1),
    ):
        assert imessage.body_text(other) is None


# ---- what is queued
async def test_first_switch_on_starts_now_and_only_ticked_chats(town: Town, places, older):
    mac = make(town, places, older=older)
    mac.say(CREW, mac.ago(town.now, minutes=30), "before the tick")
    await start(town)
    assert await town.queued(ID) == []
    a = mac.say(CREW, town.now, "lunch?")
    mine = mac.say(CREW, town.now, "yes", is_from_me=1)
    mac.say(OTHER, town.now, "not ticked")
    mac.say(ONE, town.now, "not ticked")
    mac.say(CREW, mac.ago(town.now, days=3), "old, arriving now from another device")
    await town.turn()
    rows = await town.queue(ID)
    assert [(r["outside_id"], r["thread_id"]) for r in rows] == [(a, CREW), (mine, CREW)]
    got = await fetch(town)
    assert [(m.outside_id, m.text, m.outgoing, m.sender, m.title) for m in got] == [
        (a, "lunch?", False, "+15550100001", "Crew"),
        (mine, "yes", True, "me", "Crew"),
    ]
    assert abs(got[0].at - town.now) < timedelta(seconds=2)


async def test_what_is_not_a_message(town: Town, places, older):
    mac = make(town, places, older=older)
    await start(town)
    mac.say(CREW, town.now, None, item_type=1)  # someone joined
    mac.say(CREW, town.now, None, item_type=2, group_title="New name")
    mac.say(CREW, town.now, "Loved \u201clunch?\u201d", associated_message_type=2000)
    mac.say(CREW, town.now, "Removed a like", associated_message_type=3001)
    mac.say(CREW, town.now, None, associated_message_type=1000)  # a sticker put on a message
    if not older:
        mac.say(CREW, town.now, None, date_retracted=mac.apple(town.now))
        mac.say(CREW, town.now, "", date_edited=mac.apple(town.now), is_empty=1)
    await town.turn()
    assert await town.queued(ID) == []
    assert await cursor(town) == str(mac.n)


async def test_text_from_the_body_attachments_and_what_cannot_be_read(town: Town, places, older):
    mac = make(town, places, older=older)
    await start(town)
    long = "w\u00f6rd \U0001f600 " * 6000
    ids = [
        mac.say(CREW, town.now, None, body=archived("from the body")),
        mac.say(CREW, town.now + SEC, None, body=archived(long, mutable=True)),
        mac.say(CREW, town.now + 2 * SEC, "\ufffc", body=archived("\ufffc"), attach=["image/heic"]),
        mac.say(CREW, town.now + 3 * SEC, None, attach=["video/quicktime"]),
        mac.say(CREW, town.now + 4 * SEC, "\ufffc", attach=["application/pdf"]),
        mac.say(CREW, town.now + 5 * SEC, "\ufffc\ufffc", attach=["image/png", "image/png"]),
        mac.say(CREW, town.now + 6 * SEC, "look \ufffc here", attach=["image/png"]),
        mac.say(CREW, town.now + 7 * SEC, None, body=b"\x00garbage\xff" * 100),
        mac.say(CREW, town.now + 8 * SEC, "x" * 1_000_000),
    ]
    await town.turn()
    assert await town.queued(ID) == ids
    every = await fetch(town)
    got = {m.outside_id: m.text for m in every}
    assert [got.get(i) for i in ids[:1]] == ["from the body"]
    assert got[ids[1]].startswith("w\u00f6rd \U0001f600") and len(got[ids[1]]) <= 8000
    assert [got[i] for i in ids[2:6]] == ["a photo", "a video", "a file", "2 attachments"]
    assert got[ids[6]] == "look  here" and len(got[ids[8]]) == 8000
    assert "secretfile" not in str(got)
    # words nobody can read: kept for him to look at, never dropped
    assert [(m.outside_id, m.text) for m in every if m.unreadable] == [(ids[7], "")]


async def test_edited_unsent_and_deleted_before_it_is_sorted(town: Town, places):
    mac = make(town, places)
    await start(town)
    edited = mac.say(CREW, town.now, "at five")
    unsent = mac.say(CREW, town.now, "oops")
    deleted = mac.say(CREW, town.now, "gone")
    await town.turn()
    mac.change(edited, text="at six", date_edited=mac.apple(town.now))
    mac.change(unsent, text=None, date_retracted=mac.apple(town.now))
    mac.delete(deleted)
    assert [(m.outside_id, m.text) for m in await fetch(town)] == [(edited, "at six")]


async def test_a_message_that_gets_its_chat_a_moment_later(town: Town, places):
    mac = make(town, places)
    await start(town)
    late = mac.say(CREW, town.now, "slow", join=False)
    await town.turn()
    assert await town.queued(ID) == []
    (rowid,) = mac.con.execute("SELECT ROWID FROM message WHERE guid=?", (late,)).fetchone()
    mac.join(CREW, rowid)
    nxt = mac.say(CREW, town.now, "next")
    await town.later(30 * SEC)
    assert await town.queued(ID) == [late, nxt]
    await town.later(30 * SEC)
    assert len(await town.queued(ID)) == 2


async def test_a_late_chat_is_no_reason_to_lose_a_message(town: Town, places):
    """It joins while nothing else is said, and the hub is not there for hours: it is found by the next pass."""
    mac = make(town, places)
    await start(town)
    quiet = mac.say(CREW, town.now, "said last", join=False)
    await town.later(30 * SEC)
    (rowid,) = mac.con.execute("SELECT ROWID FROM message WHERE guid=?", (quiet,)).fetchone()
    mac.join(CREW, rowid)
    await town.later(30 * SEC)
    assert await town.queued(ID) == [quiet]  # no next message was needed
    slow = mac.say(CREW, town.now, "before the night", join=False)
    await town.later(30 * SEC)
    (rowid,) = mac.con.execute("SELECT ROWID FROM message WHERE guid=?", (slow,)).fetchone()
    mac.join(CREW, rowid)
    nxt = mac.say(CREW, town.now + 5 * 60 * MIN, "in the morning")
    await town.later(6 * 60 * MIN)
    assert await town.queued(ID) == [quiet, slow, nxt]


async def test_much_at_once_comes_in_several_passes(town: Town, places, monkeypatch):
    monkeypatch.setattr(imessage, "PASS", 3)
    monkeypatch.setattr(imessage, "OVERLAP", 2)
    mac = make(town, places)
    await start(town)
    ids = [mac.say(CREW, town.now, str(i)) for i in range(20)]
    for _ in range(12):
        await town.later(30 * SEC)
    assert sorted(await town.queued(ID)) == ids and await cursor(town) == "20"


async def test_nothing_is_asked_until_connected_and_sorting(town: Town, places, monkeypatch):
    mac = make(town, places)
    opened: list[str] = []
    real = imessage._ask  # noqa: SLF001

    async def count(folder: str, request: str):
        opened.append(request)
        return await real(folder, request)

    monkeypatch.setattr(imessage, "_ask", count)
    await town.later()
    assert opened == []
    await tick(town, CREW)
    opened.clear()
    await town.later()  # ticked, not connected
    assert opened == []
    await town.connect(ID)
    await town.set("sorter_mode", "off")
    mac.say(CREW, town.now, "while off")
    await town.later()
    assert opened == [] and await town.queued(ID) == []
    await town.set("sorter_mode", "on")
    await town.later()  # starts at now again
    mac.say(CREW, town.now + SEC, "after")
    await town.later()
    assert opened and len(await town.queued(ID)) == 1
    await town.disconnect(ID)
    opened.clear()
    mac.say(CREW, town.now, "disconnected")
    await town.later()
    assert opened == [] and len(await town.queued(ID)) == 1


# ---- the ticks
async def test_ticking_connects_nothing_and_the_last_untick_disconnects(town: Town, places):
    mac = make(town, places)
    with pytest.raises(HubError, match="choose at least one chat"):
        await service.connect(town.db, HIM, ID, town.accounts, town.now)
    assert await tick(town, CREW, ONE) == ["ticked", "ticked"]
    row = await town.db.fetchone("SELECT state, collector FROM sources WHERE id='imessage'")
    assert row and tuple(row) == ("off", NAME)
    await town.connect(ID)
    await town.turn()
    town.now += MIN
    mac.say(ONE, town.now, "hello")
    mac.say(CREW, town.now, "hello")
    await town.turn()
    assert await tick(town, ONE, on=False) == ["unticked"]
    states = {r["thread_id"]: r["state"] for r in await town.queue(ID)}
    assert states == {ONE: "dropped", CREW: "waiting"}
    assert [m.thread_id for m in await fetch(town)] == [CREW]
    assert await tick(town, CREW, on=False) == ["disconnected"]
    row = await town.db.fetchone("SELECT state FROM sources WHERE id='imessage'")
    assert row and row["state"] == "off"
    audit = await town.db.fetchall("SELECT target, detail FROM audit_log")
    assert "1555" not in str([tuple(a) for a in audit]) and "chat1001" not in str(
        [tuple(a) for a in audit]
    )


async def test_ticked_again_it_starts_at_that_moment(town: Town, places):
    mac = make(town, places)
    await start(town, CREW, OTHER)
    await tick(town, OTHER, on=False)
    mac.say(OTHER, town.now, "while unticked")
    town.now += 5 * MIN
    await tick(town, OTHER)
    new = mac.say(OTHER, town.now + SEC, "after")
    town.now += MIN
    await town.turn()
    assert await town.queued(ID) == [new]


async def test_unticked_while_the_words_are_read(town: Town, places, monkeypatch):
    mac = make(town, places)
    await start(town, CREW, OTHER)
    mac.say(CREW, town.now, "a")
    mac.say(OTHER, town.now, "b")
    await town.turn()
    real = imessage._ask  # noqa: SLF001

    async def meanwhile(folder: str, request: str):
        got = await real(folder, request)
        if request.startswith("READ "):
            await town.db.conn.execute("DELETE FROM source_chats WHERE chat_id=?", (OTHER,))
            await town.db.conn.commit()
        return got

    async with town.db.write() as c:
        ptrs = await queue.take(c, town.now + timedelta(hours=1), MIN, MIN, 10, "b")
    source = await town.sources.build(town.db, ID)
    monkeypatch.setattr(imessage, "_ask", meanwhile)
    assert [m.thread_id for m in await source.fetch(ptrs)] == [CREW]


async def test_only_he_ticks_and_only_chats_that_are_there(town: Town, places):
    make(town, places)
    for press in (
        choose(town, CREW, True, AGENT),
        chats.picker(town.db, AGENT, town.cfg, town.now),
    ):
        with pytest.raises(HubError) as e:
            await press
        assert e.value.status_code == 403
    await tick(town, "iMessage;+;nothing' OR 1=1 --")  # left out, never stored
    assert await town.db.fetchall("SELECT * FROM source_chats") == []


async def test_the_picker(town: Town, places, older):
    mac = make(town, places, older=older)
    mac.chat("iMessage;+;chat3", "+15550104567", "averyveryverylongname@example.test")
    mac.say(OTHER, mac.ago(town.now, days=1), f"{MARK}")
    mac.say(CREW, town.now, f"{MARK}")
    got = await chats.picker(town.db, HIM, town.cfg, town.now)
    assert [(r.chat.name, r.chat.members) for r in got.groups] == [
        ("Crew", 2), ("Other people", 2), ("...4567, averyveryveryl@...", 2),
    ]  # fmt: skip
    assert [r.chat.name for r in got.ones] == ["+15550100009"]
    assert got.chosen == 0 and not any(r.chosen for r in got.groups + got.ones)
    assert got.groups[0].chat.last and got.groups[2].chat.last is None
    assert MARK not in repr(got)
    for query, names in (("crew", ["Crew"]), ("0104567", ["...4567, averyveryveryl@..."])):
        found = await chats.picker(town.db, HIM, town.cfg, town.now, query)
        assert [r.chat.name for r in found.groups + found.ones] == names


# ---- only ticked chats, and no words anywhere
async def test_the_words_of_an_unticked_chat_are_never_read(town: Town, places, monkeypatch):
    """Notes every byte that comes over the socket: nothing of another chat is in it, plain or in hex."""
    mac = make(town, places)
    seen: list[bytes] = []
    real = imessage._parsed  # noqa: SLF001
    monkeypatch.setattr(imessage, "_parsed", lambda data: seen.append(data) or real(data))
    await start(town)
    mac.say(OTHER, town.now, f"{MARK} text")
    mac.say(OTHER, town.now, None, body=archived(f"{MARK} body"))
    mac.say(ONE, town.now, f"{MARK} one", sender=f"{MARK}@example.test")
    mac.say(CREW, town.now, None, body=archived("fine"))
    await town.turn()
    got = await fetch(town)
    check = await imessage.check(str(places.folder), await imessage.ticked(town.db, ID), 100)
    assert [m.text for m in got] == ["fine"] and check.read == 1 and check.body == 1
    heard = b"".join(seen)
    assert b"READ" not in heard and b'"body":"' in heard
    assert MARK.encode() not in heard and MARK.encode().hex().encode() not in heard
    assert MARK not in await town.dump()
    # a pointer to a message of another chat, dressed up as one of the ticked, gives nothing
    stolen = replace((await _pointers(town))[0], outside_id="MSG-00001")
    source = await town.sources.build(town.db, ID)
    assert await source.fetch([stolen]) == []


async def _pointers(town: Town):
    async with town.db.write() as c:
        got = await queue.take(c, town.now + timedelta(hours=1), MIN, MIN, 1000, "p")
        await c.execute("UPDATE sort_queue SET state='waiting', batch_id=NULL")
    return got


async def test_the_marker_is_in_no_table_log_error_or_repr(town: Town, places, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    mac = make(town, places)
    await start(town)
    mac.say(CREW, town.now, f"{MARK} text")
    mac.say(CREW, town.now, None, body=archived(f"{MARK} body"), sender=f"{MARK}@example.test")
    mac.say(CREW, town.now, None, body=archived(MARK)[:-20])
    await town.turn()
    got = await fetch(town)
    assert any(MARK in m.text for m in got)
    seen = [repr(got), str(got), repr(await imessage.chats(str(places.folder)))]
    # broken bytes in the text column would make sqlite3 quote them in an error
    mac.con.execute("UPDATE message SET text=CAST(? AS TEXT)", (f"{MARK}".encode() + b"\xff\xfe",))
    seen.append(repr(await fetch(town)))
    mac.con.execute("DROP TABLE handle")
    for call in (fetch(town), imessage.run_once(town.db, town.now, town.cfg, name=NAME)):
        try:
            await call
        except SourceError as e:
            seen.append("".join(traceback.format_exception(e)))
    await town.later()
    await town.disconnect(ID)
    out = capsys.readouterr()
    assert MARK not in "\n".join([*seen, caplog.text, out.out, out.err, await town.dump()])


# ---- failing
def _sha(path: Path) -> dict[str, str]:
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in (path, path.with_name(path.name + "-wal"))
        if p.exists()
    }


@pytest.mark.parametrize("closed", [False, True], ids=["messages-running", "messages-closed"])
async def test_the_database_is_not_changed(town: Town, places, closed):
    mac = make(town, places)
    await start(town)
    mac.say(CREW, town.now, "x")
    if closed:
        mac.con.close()
    before = _sha(mac.path)
    await town.turn()
    assert await fetch(town) and await imessage.chats(str(places.folder))
    assert _sha(mac.path) == before


async def test_a_writer_at_work_does_not_stop_a_pass(town: Town, places):
    mac = make(town, places)
    await start(town)
    done = mac.say(CREW, town.now, "committed")
    mac.con.execute("BEGIN IMMEDIATE")
    mac.say(CREW, town.now, "not yet")
    await town.turn()
    assert await town.queued(ID) == [done]
    mac.con.execute("COMMIT")
    await town.later()
    assert len(await town.queued(ID)) == 2


async def test_a_locked_database_waits(town: Town, places):
    mac = make(town, places)
    await start(town)
    mac.say(CREW, town.now, "x")
    mac.con.execute("PRAGMA journal_mode=DELETE")
    mac.con.execute("BEGIN EXCLUSIVE")
    with pytest.raises(SourceError) as e:
        await imessage.run_once(town.db, town.now, town.cfg, name=NAME)
    assert (e.value.kind, str(e.value)) == ("transient", "busy")
    assert await town.queued(ID) == [] and await imessage.last_code(town.db) == "busy"
    mac.con.execute("COMMIT")
    await town.later()
    assert len(await town.queued(ID)) == 1 and await imessage.last_code(town.db) == "ok"


async def test_no_database_and_no_reader(town: Town, places, running):
    mac = make(town, places)
    await start(town)
    mac.con.close()

    async def code() -> tuple[str, str]:
        with pytest.raises(SourceError) as e:
            await imessage.chats(str(places.folder))
        return e.value.kind, e.value.code

    places.db.rename(places.db.with_name("moved.db"))
    assert await code() == ("gone", "no_database")
    running.stop()  # its socket stays behind, as after a crash
    assert await code() == ("transient", "no_reader")
    places.socket.unlink()
    assert await code() == ("transient", "no_reader")
    with pytest.raises(SourceError) as e:
        await imessage.run_once(town.db, town.now, town.cfg, name=NAME)
    assert e.value.code == "no_reader" and await imessage.last_code(town.db) == "no_reader"


async def test_a_change_during_a_pass_is_taken_next_time(town: Town, places, monkeypatch):
    mac = make(town, places)
    await start(town)
    first = mac.say(CREW, town.now, "first")
    real = imessage._new  # noqa: SLF001
    more: list[str] = []

    async def meanwhile(*a):
        got = await real(*a)
        more.append(mac.say(CREW, town.now, "while it was read"))
        return got

    monkeypatch.setattr(imessage, "_new", meanwhile)
    await town.turn()
    assert await town.queued(ID) == [first]
    monkeypatch.setattr(imessage, "_new", real)
    await town.later()
    assert await town.queued(ID) == [first, *more]


async def test_a_crash_between_reading_and_writing_loses_nothing(town: Town, places, monkeypatch):
    mac = make(town, places)
    await start(town)
    before = await cursor(town)
    one = mac.say(CREW, town.now, "x")

    async def die(*a: object, **k: object) -> None:
        raise RuntimeError("the power went")

    real = imessage.store.collector_ok
    monkeypatch.setattr(imessage.store, "collector_ok", die)
    with pytest.raises(RuntimeError):
        await imessage.run_once(town.db, town.now, town.cfg, name=NAME)
    assert await town.queued(ID) == [] and await cursor(town) == before
    monkeypatch.setattr(imessage.store, "collector_ok", real)
    await town.later()
    assert await town.queued(ID) == [one]


async def test_two_passes_at_once(town: Town, places):
    mac = make(town, places)
    await start(town)
    ids = [mac.say(CREW, town.now, str(i)) for i in range(30)]
    await asyncio.gather(
        *(imessage.run_once(town.db, town.now, town.cfg, name=NAME) for _ in range(4))
    )
    assert sorted(await town.queued(ID)) == ids and await cursor(town) == "30"


async def test_disconnected_during_a_pass(town: Town, places, monkeypatch):
    mac = make(town, places)
    await start(town)
    mac.say(CREW, town.now, "x")
    real = imessage._new  # noqa: SLF001

    async def meanwhile(*a):
        got = await real(*a)
        await town.disconnect(ID)
        return got

    monkeypatch.setattr(imessage, "_new", meanwhile)
    await imessage.run_once(town.db, town.now, town.cfg, name=NAME)
    assert await town.queued(ID) == [] and await cursor(town) is None


async def test_the_loop_says_only_its_own_word_and_recovers(town: Town, places, caplog):
    mac = make(town, places)
    await start(town)
    places.db.rename(places.db.with_name("moved.db"))
    await town.later()
    assert "collector imessage:imessage: gone (no_database)" in caplog.text
    assert await imessage.last_code(town.db) == "no_database"
    assert isinstance(town.collectors, Collectors)
    places.db.with_name("moved.db").rename(places.db)
    await town.later()
    assert await imessage.last_code(town.db) == "ok" and mac.path == places.db


async def test_forget_takes_the_ticks_and_the_queue(town: Town, places):
    mac = make(town, places)
    await start(town)
    mac.say(CREW, town.now, "x")
    await town.turn()
    await town.disconnect(ID)
    assert await service.forget(town.db, HIM, ID) == 2
    assert await town.db.fetchall("SELECT * FROM source_chats") == []


# ---- the proof
async def test_the_proof_prints_numbers_only(town: Town, places, capsys):
    spec = importlib.util.spec_from_file_location(
        "check_messages", "scripts/board_check_messages.py"
    )
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    mac = make(town, places)
    await start(town)
    mac.say(CREW, town.now, f"{MARK}", sender=f"{MARK}@example.test")
    mac.say(CREW, town.now, None, body=archived(MARK))
    mac.say(OTHER, town.now, MARK)
    await town.turn()
    db_file = await town.db.fetchone("PRAGMA database_list")
    assert db_file
    args = ["--hub-db", db_file["file"], "--reader", str(places.folder)]
    capsys.readouterr()
    assert await asyncio.to_thread(script.main, args) == 0
    out = capsys.readouterr().out
    assert (
        "chats: 3;" in out
        and "1 with plain text, 1 read from attributedBody" in out
        and "it could read it" in out
        and "answers: yes; version 3" in out
        and "may read Messages: yes" in out
    )
    for secret in (MARK, "Crew", "1555", "chat1001", "example"):
        assert secret.lower() not in out.lower()
    mac.con.close()
    places.db.rename(places.db.with_name("moved.db"))
    assert await asyncio.to_thread(script.main, args) == 1
    assert "there is no Messages database" in capsys.readouterr().out
    assert await asyncio.to_thread(script.main, [*args[:3], str(places.folder / "none")]) == 1
    assert "answers: no, the reader does not answer" in capsys.readouterr().out


# ---- the wish and the list
def wished(places: Places) -> list[str]:
    return places.wish.read_text().splitlines()


async def press(town: Town, *ids: str, on: bool = True) -> None:
    """Ticked on the page; allow-chats not run."""
    for i in ids:
        await choose(town, i, on)


async def test_a_tick_is_a_wish_until_he_allows_it(town: Town, places):
    mac = make(town, places)
    places.allow()
    await press(town, CREW, ONE)
    assert wished(places) == sorted([CREW, ONE])  # ids alone: no time, no name
    assert places.wish.stat().st_mode & 0o777 == 0o600 and places.allowed.read_text() == ""
    await town.connect(ID)
    await town.turn()
    assert await imessage.last_code(town.db) == "waits"
    town.now += MIN
    mac.say(CREW, town.now, "ticked, not allowed yet")
    await town.later()
    assert await town.queued(ID) == []
    before = await cursor(town)
    places.approve(town.now + SEC)
    new = mac.say(CREW, town.now + 2 * SEC, "allowed")
    await town.later()
    assert await town.queued(ID) == [new] and await imessage.last_code(town.db) == "ok"
    assert before is not None and [m.text for m in await fetch(town)] == ["allowed"]

    # unticked: at once for the hub, for the reader with the next allow-chats
    await press(town, ONE, on=False)
    assert wished(places) == [CREW] and ONE in places.allowed.read_text()
    mac.say(ONE, town.now, "no more")
    await town.later()
    assert await town.queued(ID) == [new] and await imessage.last_code(town.db) == "waits"


async def test_the_hub_writes_the_wish_and_never_the_list(town: Town, places):
    make(town, places)
    places.allow("1 iMessage;+;someone-else")
    held = places.allowed.read_bytes()
    await press(town, CREW)
    await town.connect(ID)
    await town.turn()
    before = places.wish.stat().st_ino
    await town.later()
    assert places.wish.stat().st_ino == before  # not written again when nothing differs
    places.wish.write_text("changed by another hand\n")
    await town.later()
    assert wished(places) == [CREW]
    await town.disconnect(ID)  # a pause: what he chose stays chosen
    await town.turn()
    assert wished(places) == [CREW]
    assert await service.forget(town.db, HIM, ID) >= 1
    await town.later()
    assert wished(places) == [] and places.allowed.read_bytes() == held
    assert sorted(p.name for p in places.folder.iterdir()) == ["allowed", "reader.sock"]
    assert [p.name for p in places.wish.parent.iterdir()] == ["messages-wish"]


async def test_a_hub_where_nothing_was_ever_chosen_leaves_the_wish_alone(town: Town, places):
    make(town, places)
    places.wish.parent.mkdir(parents=True)
    places.wish.write_text("of another hub\n")
    await town.turn()
    assert wished(places) == ["of another hub"]


async def test_nothing_is_written_where_no_wish_is_wanted(town: Town, places, caplog):
    make(town, places)
    town.cfg = replace(town.cfg, messages_wish="")
    await press(town, CREW)
    assert not places.wish.exists()
    blocked = places.home / "a-file"
    blocked.write_text("")
    town.cfg = replace(town.cfg, messages_wish=str(blocked / "wish"))
    await press(town, ONE)  # a failure is said and stops nothing
    assert "no_wish" in caplog.text and "1555" not in caplog.text


async def test_a_link_for_the_wish_is_replaced_not_followed(town: Town, places):
    make(town, places)
    elsewhere = places.home / "elsewhere"
    elsewhere.write_text("keep")
    places.wish.parent.mkdir(parents=True)
    places.wish.symlink_to(elsewhere)
    await press(town, CREW)
    assert elsewhere.read_text() == "keep" and not places.wish.is_symlink()
    assert wished(places) == [CREW]


async def test_a_list_that_does_not_count_loses_nothing(town: Town, places):
    mac = make(town, places)
    await start(town)
    guid = mac.say(CREW, town.now, "x")
    before = await cursor(town)
    places.folder.chmod(0o775)
    with pytest.raises(SourceError) as e:
        await imessage.run_once(town.db, town.now, town.cfg, name=NAME)
    assert e.value.code == "no_allow" and await cursor(town) == before
    assert (await chats.picker(town.db, HIM, town.cfg, town.now)).list_bad
    places.folder.chmod(0o755)
    await town.later()
    assert await town.queued(ID) == [guid]


# ---- a socket that lies
class Liar:
    """Stands where the reader would. `answers` maps the first word of a request to bytes, or None: never answer."""

    def __init__(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="mr-liar-", dir="/tmp"))
        self.folder.chmod(0o700)
        self.asked: list[str] = []
        self.answers: dict[str, bytes | None] = {}
        self.endless = False
        self.server: asyncio.Server | None = None

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request = (await reader.readline()).decode().strip()
        self.asked.append(request)
        answer = self.answers.get(request.split(" ")[0], b"")
        try:
            if self.endless:
                while True:
                    writer.write(b'{"row":1}\n' * 1000)
                    await writer.drain()
            if answer is None:
                await reader.read()  # until the hub gives up
            else:
                writer.write(answer)
                await writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()


@pytest.fixture
async def liar(town: Town) -> AsyncIterator[Liar]:
    it = Liar()
    it.server = await asyncio.start_unix_server(it.serve, str(it.folder / "reader.sock"))
    point(town, it.folder)
    yield it
    it.server.close()
    shutil.rmtree(it.folder, ignore_errors=True)


def said(*rows: dict, **end: object) -> bytes:
    last = {"end": True, "version": 3, "allowed": 1, "n": len(rows), "more": False, **end}
    return "".join(json.dumps(x) + "\n" for x in (*rows, last)).encode()


async def code_of(call) -> tuple[str, str]:
    with pytest.raises(SourceError) as e:
        await call
    assert MARK not in "".join(traceback.format_exception(e.value))
    return e.value.kind, e.value.code


GARBAGE = {
    "nothing": b"",
    "no json": f"{MARK}\n".encode(),
    "a list": b"[1]\n",
    "half a line": b'{"end":true}',
    "no end": b'{"row":1}\n',
    "an end that is not true": b'{"end":1}\n',
    "two ends": b'{"end":true}\n{"end":true}\n',
    "an empty line": b'\n{"end":true}\n',
    "deep nesting": b"[" * 100_000 + b"\n",
    "broken utf-8": b'{"end":true,"a":"\xff"}\n',
    "a word of its own": f'{{"error":"{MARK}"}}\n'.encode(),
    "an error that is no word": b'{"error":["busy"]}\n',
    "bad_request": b'{"error":"bad_request"}\n',
}


@pytest.mark.parametrize("answer", GARBAGE.values(), ids=list(GARBAGE))
async def test_wrong_answers(liar: Liar, answer):
    liar.answers["CHATS"] = answer
    assert await code_of(imessage.chats(str(liar.folder))) == ("transient", "bad_answer")


@pytest.mark.parametrize(
    ("word", "kind"),
    [("no_access", "signed_out"), ("no_database", "gone"), ("busy", "transient"), ("malformed", "transient")],
)  # fmt: skip
async def test_what_the_reader_says_becomes_the_sources_word(liar: Liar, word, kind):
    liar.answers["CHATS"] = json.dumps({"error": word, "version": 3}).encode() + b"\n"
    assert await code_of(imessage.chats(str(liar.folder))) == (kind, word)


async def test_endless_and_never(liar: Liar, monkeypatch):
    monkeypatch.setattr(imessage, "MAX_ANSWER", 200_000)
    liar.endless = True
    assert await code_of(imessage.chats(str(liar.folder))) == ("transient", "bad_answer")
    liar.endless, liar.answers["CHATS"] = False, None
    monkeypatch.setattr(imessage, "TIMEOUT_S", 0.3)
    assert await code_of(imessage.chats(str(liar.folder))) == ("transient", "slow")


def row_of(town: Town, guid: str, chat: str, at: datetime, row: int = 1, **more: object) -> dict:
    date = int((at.timestamp() - imessage.EPOCH) * 1e9)
    return {"row": row, "id": guid, "chat": chat, "date": date, "item": 0, "assoc": 0,
            "retracted": 0, "unsent": 0, **more}  # fmt: skip


async def lied_to(town: Town, liar: Liar) -> None:
    """Connected, one chat ticked, and a first pass behind it."""
    liar.answers["CHATS"] = said(
        {"id": CREW, "name": "Crew", "style": 43, "members": 2, "handles": [], "date": None}
    )
    liar.answers["HEAD"] = said(head=1)
    liar.answers["LIST"] = said({"id": CREW, "since": 1})
    await tick(town, CREW)
    await town.connect(ID)
    await town.turn()
    town.now += MIN
    liar.answers["HEAD"] = said(head=50)


async def test_the_hub_drops_what_was_not_ticked(town: Town, liar: Liar):
    await lied_to(town, liar)
    now = town.now
    liar.answers["NEW"] = said(
        row_of(town, "other", OTHER, now, 2),
        row_of(town, "old", CREW, now - timedelta(days=1), 3),
        row_of(town, "tapback", CREW, now, 4, assoc=2000),
        row_of(town, "system", CREW, now, 5, item=1),
        row_of(town, "unsent", CREW, now, 6, retracted=1),
        {**row_of(town, "typed", CREW, now, 7), "item": "0"},
        {**row_of(town, "nodate", CREW, now, 8), "date": "today"},
        {**row_of(town, "huge", CREW, now, 9), "date": 10**30},
        {"id": "bare"},
        row_of(town, "good", CREW, now, 10),
    )
    await town.turn()
    assert await town.queued(ID) == ["good"] and await cursor(town) == "50"
    source = await town.sources.build(town.db, ID)
    pointer = (await _pointers(town))[0]
    for lie in (
        row_of(town, "good", OTHER, now),  # another chat
        row_of(town, "another", CREW, now),  # another message
        row_of(town, "good", CREW, now - timedelta(days=1)),  # from before the tick
    ):
        liar.answers["READ"] = said({**lie, "text": MARK, "mine": 0, "handle": MARK})
        assert await source.fetch([pointer]) == []
    liar.answers["READ"] = said(
        {**row_of(town, "good", CREW, now), "text": 5, "body": "zz", "files": 1, "attach": 7,
         "mine": "yes", "handle": ["x"]}
    )  # fmt: skip
    assert [(m.text, m.sender, m.outgoing) for m in await source.fetch([pointer])] == [
        ("a file", "", False)
    ]


async def test_a_reader_without_a_list_loses_nothing(town: Town, liar: Liar):
    await lied_to(town, liar)
    before, good = await cursor(town), liar.answers["LIST"]

    async def code() -> str:
        return (await code_of(imessage.run_once(town.db, town.now, town.cfg, name=NAME)))[1]

    liar.answers["LIST"] = said(allowed=-1)
    assert await code() == "no_allow"
    for lie in (
        {"id": CREW},
        {"id": 5, "since": 1},
        {"id": CREW, "since": -1},
        {"id": CREW, "since": 2**62},
    ):
        liar.answers["LIST"] = said(lie)
        assert await code() == "bad_answer"
    liar.answers["LIST"], liar.answers["NEW"] = good, said(allowed=-1)
    assert await code() == "no_allow" and await cursor(town) == before
    liar.answers["NEW"] = said(row_of(town, "good", CREW, town.now, 2))
    await town.later()
    assert await town.queued(ID) == ["good"]
    source = await town.sources.build(town.db, ID)
    liar.answers["READ"] = said(allowed=-1)
    assert await code_of(source.fetch(await _pointers(town))) == ("transient", "no_allow")


@pytest.mark.parametrize("head", [None, -1, "5", 2**70])
async def test_a_head_that_is_no_row_number(town: Town, liar: Liar, head):
    await lied_to(town, liar)
    liar.answers["HEAD"] = said(head=head)
    assert await code_of(imessage.run_once(town.db, town.now, town.cfg, name=NAME)) == (
        "transient",
        "bad_answer",
    )


async def test_an_older_reader_still_reads_and_is_said(town: Town, liar: Liar):
    await lied_to(town, liar)
    liar.answers["HEAD"] = said(head=50, version=0)
    liar.answers["NEW"] = said(row_of(town, "good", CREW, town.now, 2))
    liar.answers["CHATS"] = said(version=0)
    await town.turn()
    assert await town.queued(ID) == ["good"] and await imessage.last_code(town.db) == "old_reader"
    assert (await chats.picker(town.db, HIM, town.cfg, town.now)).old


async def test_the_alarm_of_messages_names_full_disk_access(town: Town, places, running):
    make(town, places)
    await start(town)
    running.stop()
    for _ in range(13):
        await town.later()
    end = " for 10 min. Items may be out of date; it may need Full Disk Access again."
    rows = await town.db.fetchall("SELECT text, \"full\" FROM item_outbox WHERE purpose='alarm'")
    assert [tuple(r) for r in rows] == [
        (f"No news from imessage{end}", f"No news from iMessage group chats{end}")
    ]
