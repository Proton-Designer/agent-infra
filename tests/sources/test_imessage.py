"""iMessage as a source (hub/sources/imessage.py, chats.py) on a made-up chat.db built by tests/sources/chatdb.py."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import logging
import random
import sqlite3
import traceback
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from hub.collectors.loop import Collectors
from hub.rooms.errors import HubError
from hub.sources import chats, imessage, queue, service
from hub.sources.base import Message, SourceError
from tests.collectors.conftest import MARK
from tests.sources.chatdb import ChatDB, archived
from tests.sources.conftest import AGENT, HIM, MIN, SEC, Town

CREW = "iMessage;+;chat1001"
OTHER = "iMessage;+;chat2002"
ONE = "iMessage;-;+15550100009"
ID = "imessage"
NAME = "imessage:imessage"


def make(town: Town, tmp_path: Path, *, older: bool = False) -> ChatDB:
    mac = ChatDB(tmp_path / "chat.db", older=older)
    point(town, mac.path)
    mac.chat(CREW, "+15550100001", "bo@example.test", name="Crew")
    mac.chat(OTHER, "+15550100002", "+15550100003", name="Other people")
    mac.chat(ONE, "+15550100009")
    return mac


def point(town: Town, path: Path) -> None:
    town.cfg = replace(town.cfg, imessage_db=str(path))
    town.collectors.cfg = town.cfg


async def tick(town: Town, *ids: str, on: bool = True) -> list[str]:
    return [await chats.choose(town.db, HIM, town.cfg, i, on, town.now) for i in ids]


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
async def test_first_switch_on_starts_now_and_only_ticked_chats(town: Town, tmp_path, older):
    mac = make(town, tmp_path, older=older)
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


async def test_what_is_not_a_message(town: Town, tmp_path, older):
    mac = make(town, tmp_path, older=older)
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


async def test_text_from_the_body_attachments_and_what_cannot_be_read(town: Town, tmp_path, older):
    mac = make(town, tmp_path, older=older)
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
    got = {m.outside_id: m.text for m in await fetch(town)}
    assert [got.get(i) for i in ids[:1]] == ["from the body"]
    assert got[ids[1]].startswith("w\u00f6rd \U0001f600") and len(got[ids[1]]) <= 8000
    assert [got[i] for i in ids[2:6]] == ["a photo", "a video", "a file", "2 attachments"]
    assert got[ids[6]] == "look  here" and ids[7] not in got and len(got[ids[8]]) == 8000
    assert "secretfile" not in str(got)


async def test_edited_unsent_and_deleted_before_it_is_sorted(town: Town, tmp_path):
    mac = make(town, tmp_path)
    await start(town)
    edited = mac.say(CREW, town.now, "at five")
    unsent = mac.say(CREW, town.now, "oops")
    deleted = mac.say(CREW, town.now, "gone")
    await town.turn()
    mac.change(edited, text="at six", date_edited=mac.apple(town.now))
    mac.change(unsent, text=None, date_retracted=mac.apple(town.now))
    mac.delete(deleted)
    assert [(m.outside_id, m.text) for m in await fetch(town)] == [(edited, "at six")]


async def test_a_message_that_gets_its_chat_a_moment_later(town: Town, tmp_path):
    mac = make(town, tmp_path)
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


async def test_much_at_once_comes_in_several_passes(town: Town, tmp_path, monkeypatch):
    monkeypatch.setattr(imessage, "PASS", 3)
    monkeypatch.setattr(imessage, "OVERLAP", 2)
    mac = make(town, tmp_path)
    await start(town)
    ids = [mac.say(CREW, town.now, str(i)) for i in range(20)]
    for _ in range(12):
        await town.later(30 * SEC)
    assert sorted(await town.queued(ID)) == ids and await cursor(town) == "20"


async def test_nothing_is_opened_until_connected_and_sorting(town: Town, tmp_path, monkeypatch):
    mac = make(town, tmp_path)
    opened: list[str] = []
    real = imessage._opened  # noqa: SLF001

    def count(path: str):
        opened.append(path)
        return real(path)

    monkeypatch.setattr(imessage, "_opened", count)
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
async def test_ticking_connects_nothing_and_the_last_untick_disconnects(town: Town, tmp_path):
    mac = make(town, tmp_path)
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


async def test_ticked_again_it_starts_at_that_moment(town: Town, tmp_path):
    mac = make(town, tmp_path)
    await start(town, CREW, OTHER)
    await tick(town, OTHER, on=False)
    mac.say(OTHER, town.now, "while unticked")
    town.now += 5 * MIN
    await tick(town, OTHER)
    new = mac.say(OTHER, town.now + SEC, "after")
    town.now += MIN
    await town.turn()
    assert await town.queued(ID) == [new]


async def test_unticked_while_the_words_are_read(town: Town, tmp_path, monkeypatch):
    mac = make(town, tmp_path)
    await start(town, CREW, OTHER)
    mac.say(CREW, town.now, "a")
    mac.say(OTHER, town.now, "b")
    await town.turn()
    real = imessage._in_thread  # noqa: SLF001

    async def meanwhile(path, read):
        got = await real(path, read)
        await town.db.conn.execute("DELETE FROM source_chats WHERE chat_id=?", (OTHER,))
        await town.db.conn.commit()
        return got

    async with town.db.write() as c:
        ptrs = await queue.take(c, town.now + timedelta(hours=1), MIN, MIN, 10, "b")
    source = await town.sources.build(town.db, ID)
    monkeypatch.setattr(imessage, "_in_thread", meanwhile)
    assert [m.thread_id for m in await source.fetch(ptrs)] == [CREW]


async def test_only_he_ticks_and_only_chats_that_are_there(town: Town, tmp_path):
    make(town, tmp_path)
    for press in (
        chats.choose(town.db, AGENT, town.cfg, CREW, True, town.now),
        chats.picker(town.db, AGENT, town.cfg, town.now),
    ):
        with pytest.raises(HubError) as e:
            await press
        assert e.value.status_code == 403
    with pytest.raises(HubError, match="not there"):
        await tick(town, "iMessage;+;nothing' OR 1=1 --")
    assert await town.db.fetchall("SELECT * FROM source_chats") == []


async def test_the_picker(town: Town, tmp_path, older):
    mac = make(town, tmp_path, older=older)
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
async def test_the_words_of_an_unticked_chat_are_never_read(town: Town, tmp_path, monkeypatch):
    """Notes every text SQLite hands to us and every body that is parsed: nothing of another chat is among them."""
    mac = make(town, tmp_path)
    seen: list[str] = []
    real_body, real_opened = imessage.body_text, imessage._opened  # noqa: SLF001

    @contextmanager
    def watched(path: str):
        with real_opened(path) as con:
            con.text_factory = lambda b: seen.append(b.decode("utf-8", "replace")) or seen[-1]
            yield con

    monkeypatch.setattr(imessage, "_opened", watched)
    monkeypatch.setattr(imessage, "body_text", lambda b: seen.append(repr(b)) or real_body(b))
    await start(town)
    mac.say(OTHER, town.now, f"{MARK} text")
    mac.say(OTHER, town.now, None, body=archived(f"{MARK} body"))
    mac.say(ONE, town.now, f"{MARK} one", sender=f"{MARK}@example.test")
    mac.say(CREW, town.now, None, body=archived("fine"))
    await town.turn()
    got = await fetch(town)
    check = imessage.check(str(mac.path), await imessage.ticked(town.db, ID), 100)
    assert [m.text for m in got] == ["fine"] and check.read == 1 and check.body == 1
    assert seen and MARK not in "".join(seen)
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


async def test_the_marker_is_in_no_table_log_error_or_repr(town: Town, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    mac = make(town, tmp_path)
    await start(town)
    mac.say(CREW, town.now, f"{MARK} text")
    mac.say(CREW, town.now, None, body=archived(f"{MARK} body"), sender=f"{MARK}@example.test")
    mac.say(CREW, town.now, None, body=archived(MARK)[:-20])
    await town.turn()
    got = await fetch(town)
    assert any(MARK in m.text for m in got)
    seen = [repr(got), str(got), repr(await imessage.chats(str(mac.path)))]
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
async def test_the_database_is_not_changed(town: Town, tmp_path, closed):
    mac = make(town, tmp_path)
    await start(town)
    mac.say(CREW, town.now, "x")
    if closed:
        mac.con.close()
    before = _sha(mac.path)
    await town.turn()
    assert await fetch(town) and await imessage.chats(str(mac.path))
    after = _sha(mac.path)
    assert after["chat.db"] == before["chat.db"]
    assert after.get("chat.db-wal", "") in (
        before.get("chat.db-wal", ""),
        hashlib.sha256(b"").hexdigest(),
        "",
    )


async def test_a_writer_at_work_does_not_stop_a_pass(town: Town, tmp_path):
    mac = make(town, tmp_path)
    await start(town)
    done = mac.say(CREW, town.now, "committed")
    mac.con.execute("BEGIN IMMEDIATE")
    mac.say(CREW, town.now, "not yet")
    await town.turn()
    assert await town.queued(ID) == [done]
    mac.con.execute("COMMIT")
    await town.later()
    assert len(await town.queued(ID)) == 2


async def test_a_locked_database_waits(town: Town, tmp_path, monkeypatch):
    monkeypatch.setattr(imessage, "BUSY_S", 0.1)
    mac = make(town, tmp_path)
    await start(town)
    mac.say(CREW, town.now, "x")
    mac.con.execute("PRAGMA journal_mode=DELETE")
    mac.con.execute("BEGIN EXCLUSIVE")
    with pytest.raises(SourceError) as e:
        await imessage.run_once(town.db, town.now, town.cfg, name=NAME)
    assert (e.value.kind, str(e.value)) == ("transient", "locked")
    assert await town.queued(ID) == [] and await imessage.last_code(town.db) == "locked"
    mac.con.execute("COMMIT")
    await town.later()
    assert len(await town.queued(ID)) == 1 and await imessage.last_code(town.db) == "ok"


@pytest.mark.parametrize(
    ("sqlite_says", "kind", "code"),
    [("SQLITE_AUTH", "signed_out", "no_access"), ("SQLITE_CANTOPEN", "signed_out", "no_access"),
     ("SQLITE_PERM", "signed_out", "no_access"), ("SQLITE_BUSY", "transient", "locked"),
     ("SQLITE_CORRUPT", "transient", "malformed"), ("SQLITE_IOERR_READ", "transient", "unreadable")],
)  # fmt: skip
async def test_what_sqlite_says_becomes_our_own_word(
    tmp_path, monkeypatch, sqlite_says, kind, code
):
    (tmp_path / "chat.db").write_bytes(b"")

    def refuse(*a: object, **k: object):
        e = sqlite3.OperationalError(f"authorization denied {MARK}")
        e.sqlite_errorname = sqlite_says
        raise e

    monkeypatch.setattr(sqlite3, "connect", refuse)
    with pytest.raises(SourceError) as got:
        await imessage.chats(str(tmp_path / "chat.db"))
    assert (got.value.kind, got.value.code) == (kind, code)
    assert MARK not in "".join(traceback.format_exception(got.value))


async def test_no_file_no_permission_and_not_a_database(tmp_path, monkeypatch):
    async def code(path: Path) -> tuple[str, str]:
        with pytest.raises(SourceError) as e:
            await imessage.chats(str(path))
        return e.value.kind, e.value.code

    assert await code(tmp_path / "none.db") == ("gone", "no_database")
    (tmp_path / "junk.db").write_bytes(b"not a database " * 500)
    assert await code(tmp_path / "junk.db") == ("transient", "malformed")
    sqlite3.connect(tmp_path / "empty.db").execute("CREATE TABLE t(x)").connection.close()
    assert await code(tmp_path / "empty.db") == ("transient", "unreadable")

    def denied(*a: object, **k: object):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(imessage.os, "stat", denied)
    assert await code(tmp_path / "junk.db") == ("signed_out", "no_access")


async def test_a_path_with_odd_characters(tmp_path):
    folder = tmp_path / "a ?#%20 b"
    folder.mkdir()
    mac = ChatDB(folder / "chat.db")
    mac.chat(CREW, "+15550100001", "+15550100002", name="Crew")
    assert [c.name for c in await imessage.chats(str(mac.path))] == ["Crew"]
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("a")) == [folder.name]


async def test_a_change_during_a_pass_is_taken_next_time(town: Town, tmp_path, monkeypatch):
    mac = make(town, tmp_path)
    await start(town)
    first = mac.say(CREW, town.now, "first")
    real = imessage._in_thread  # noqa: SLF001
    more: list[str] = []

    async def meanwhile(path, read):
        got = await real(path, read)
        more.append(mac.say(CREW, town.now, "while it was read"))
        return got

    monkeypatch.setattr(imessage, "_in_thread", meanwhile)
    await town.turn()
    assert await town.queued(ID) == [first]
    monkeypatch.setattr(imessage, "_in_thread", real)
    await town.later()
    assert await town.queued(ID) == [first, *more]


async def test_a_crash_between_reading_and_writing_loses_nothing(town: Town, tmp_path, monkeypatch):
    mac = make(town, tmp_path)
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


async def test_two_passes_at_once(town: Town, tmp_path):
    mac = make(town, tmp_path)
    await start(town)
    ids = [mac.say(CREW, town.now, str(i)) for i in range(30)]
    await asyncio.gather(
        *(imessage.run_once(town.db, town.now, town.cfg, name=NAME) for _ in range(4))
    )
    assert sorted(await town.queued(ID)) == ids and await cursor(town) == "30"


async def test_disconnected_during_a_pass(town: Town, tmp_path, monkeypatch):
    mac = make(town, tmp_path)
    await start(town)
    mac.say(CREW, town.now, "x")
    real = imessage._in_thread  # noqa: SLF001

    async def meanwhile(path, read):
        got = await real(path, read)
        await town.disconnect(ID)
        return got

    monkeypatch.setattr(imessage, "_in_thread", meanwhile)
    await imessage.run_once(town.db, town.now, town.cfg, name=NAME)
    assert await town.queued(ID) == [] and await cursor(town) is None


async def test_the_loop_says_only_its_own_word_and_recovers(town: Town, tmp_path, caplog):
    mac = make(town, tmp_path)
    await start(town)
    point(town, tmp_path / "moved.db")
    await town.later()
    assert "collector imessage:imessage: gone (no_database)" in caplog.text
    assert await imessage.last_code(town.db) == "no_database"
    assert isinstance(town.collectors, Collectors)
    point(town, mac.path)
    await town.later()
    assert await imessage.last_code(town.db) == "ok"


async def test_forget_takes_the_ticks_and_the_queue(town: Town, tmp_path):
    mac = make(town, tmp_path)
    await start(town)
    mac.say(CREW, town.now, "x")
    await town.turn()
    await town.disconnect(ID)
    assert await service.forget(town.db, HIM, ID) == 2
    assert await town.db.fetchall("SELECT * FROM source_chats") == []


# ---- the proof
async def test_the_proof_prints_numbers_only(town: Town, tmp_path, capsys):
    spec = importlib.util.spec_from_file_location(
        "check_messages", "scripts/board_check_messages.py"
    )
    assert spec and spec.loader
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    mac = make(town, tmp_path)
    await start(town)
    mac.say(CREW, town.now, f"{MARK}", sender=f"{MARK}@example.test")
    mac.say(CREW, town.now, None, body=archived(MARK))
    mac.say(OTHER, town.now, MARK)
    await town.turn()
    db_file = await town.db.fetchone("PRAGMA database_list")
    assert db_file
    args = ["--hub-db", db_file["file"], "--messages", str(mac.path)]
    capsys.readouterr()
    assert await asyncio.to_thread(script.main, args) == 0
    out = capsys.readouterr().out
    assert (
        "chats: 3;" in out
        and "1 with plain text, 1 read from attributedBody" in out
        and "it could read it" in out
    )
    for secret in (MARK, "Crew", "1555", "chat1001", "example"):
        assert secret.lower() not in out.lower()
    assert await asyncio.to_thread(script.main, [*args[:3], str(tmp_path / "none.db")]) == 1
    assert "no such file" in capsys.readouterr().out
