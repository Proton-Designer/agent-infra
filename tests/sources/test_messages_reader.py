"""The Messages reader (integrations/messages-reader/reader.c), built with the address and undefined-behaviour sanitizers, on a
made-up chat.db: what it gives, what it never gives, hostile requests and files, and that it leaves the database as it was."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import random
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import time
import warnings
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hub.sources import imessage
from tests.sources.chatdb import ChatDB, archived
from tests.sources.reader import SOURCE, Places, Reader, binary, connect, fresh, raw

CREW, OTHER, ONE = "iMessage;+;chat1", "iMessage;+;chat2", "iMessage;-;+15550100009"
SECRET = "KINGFISHER-never-given"
NOW = datetime(2027, 1, 5, 16, 0, tzinfo=UTC)
ROOT = os.getuid() == 0
ROOT_ONLY = pytest.mark.skipif(
    not ROOT, reason="needs root, to be or to give a file to another user"
)


def micros(at: datetime) -> int:
    return round(at.timestamp() * 1_000_000)


def ticked(chat: str, since: datetime = NOW - timedelta(minutes=5)) -> str:
    return f"{micros(since)} {chat}"


@pytest.fixture
def places() -> Places:
    return fresh()


@pytest.fixture
def reader(places: Places) -> Iterator[Reader]:
    running = Reader(places, sanitized=True)
    assert running.listening, running.first
    yield running
    running.stop()


@pytest.fixture(params=[False, True], ids=["newer", "older"])
def older(request) -> bool:
    return request.param


def make(places: Places, *, older: bool = False) -> ChatDB:
    mac = ChatDB(places.db, older=older)
    mac.chat(CREW, "+15550100001", "bo@example.test", name="Crew")
    mac.chat(OTHER, "+15550100002", "+15550100003", name="Other people")
    mac.chat(ONE, "+15550100009")
    return mac


def ask(places: Places, request: str | bytes) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Rows and the last line. Every line has to be JSON in UTF-8."""
    data = raw(places, (request.encode() if isinstance(request, str) else request) + b"\n")
    assert data.endswith(b"\n"), data[:200]
    lines = [json.loads(x.decode("utf-8")) for x in data[:-1].split(b"\n")]
    return lines[:-1], lines[-1]


def error(places: Places, request: str | bytes) -> str:
    rows, end = ask(places, request)
    assert rows == [] and set(end) == {"error", "version"}, end
    return end["error"]


def ids(places: Places) -> list[str]:
    return [r["id"] for r in ask(places, "NEW 0 1000")[0]]


def snapshot(folder: Path, *, shm: bool = False) -> dict[str, str]:
    """Every file there, with its bytes. SQLite's -shm index is shared memory of the readers and writers, not data."""
    return {
        p.name: hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(folder.iterdir())
        if shm or not p.name.endswith("-shm")
    }


def every_request(places: Places, guids: list[str]) -> bytes:
    out = [
        raw(places, f"{r}\n".encode()) for r in ("CHECK", "HEAD", "CHATS", "NEW 0 1000", "NEW 1 1")
    ]
    out += [raw(places, f"READ {g}\n".encode()) for g in guids]
    return b"".join(out)


# ---- what it gives
def test_it_says_its_version(places):
    said = subprocess.run(
        [str(binary(True)), "--version"], capture_output=True, text=True, timeout=30
    )
    source = SOURCE.read_text()
    version = re.search(r"#define SOURCE_VERSION (\d+)", source)
    assert version and said.stdout.strip() == version[1] == str(imessage.READER_VERSION)
    assert "getenv" not in source  # its paths come from the password database alone
    bad = subprocess.run([str(binary(True)), "--base=/tmp"], capture_output=True, timeout=30)
    assert bad.returncode == 2


def test_the_socket_is_the_users_alone(places, reader):
    assert places.socket.stat().st_mode & 0o777 == 0o600
    assert places.folder.stat().st_mode & 0o777 == 0o700


def test_the_requests(places, reader, older):
    mac = make(places, older=older)
    mine = mac.say(CREW, NOW, "lunch?", is_from_me=1)
    body = mac.say(CREW, NOW, None, body=archived("from the body"), attach=["image/heic"])
    mac.say(OTHER, NOW, "no")
    places.allow(ticked(CREW))
    rows, end = ask(places, "CHECK")
    assert rows == [] and end == {
        "end": True, "version": 2, "allowed": 1, "db": "ok", "chats": 3, "newest": mac.apple(NOW),
    }  # fmt: skip
    assert ask(places, "HEAD")[1]["head"] == 3
    rows, end = ask(places, "CHATS")
    assert end["n"] == 3 and not end["more"]
    by = {r["id"]: r for r in rows}
    assert set(by[CREW]) == {"id", "name", "style", "members", "date", "handles"}
    assert (by[CREW]["name"], by[CREW]["members"], by[CREW]["style"]) == ("Crew", 2, 43)
    assert by[ONE]["handles"] == ["+15550100009"] and by[ONE]["date"] is None
    rows, end = ask(places, "NEW 0 1000")
    assert [(r["row"], r["id"], r["chat"]) for r in rows] == [(1, mine, CREW), (2, body, CREW)]
    assert set(rows[0]) == {"row", "id", "chat", "date", "item", "assoc", "retracted", "unsent"}
    assert [r["id"] for r in ask(places, "NEW 1 1000")[0]] == [body]
    assert [r["id"] for r in ask(places, "NEW 0 1")[0]] == [mine]
    (r,), _ = ask(places, f"READ {mine}")
    assert (r["text"], r["mine"], r["body"], r["handle"]) == ("lunch?", 1, None, "+15550100001")
    (r,), _ = ask(places, f"READ {body}")
    assert r["text"] == "" and imessage.body_text(bytes.fromhex(r["body"])) == "from the body"
    assert (r["files"], r["attach"]) == (1, ["image/heic"])


def test_reactions_and_system_rows_are_marked(places, reader):
    mac = make(places)
    mac.say(CREW, NOW, None, item_type=1)
    mac.say(CREW, NOW, "Loved", associated_message_type=2000)
    mac.say(CREW, NOW, None, date_retracted=mac.apple(NOW))
    mac.say(CREW, NOW, "", date_edited=mac.apple(NOW), is_empty=1)
    places.allow(ticked(CREW))
    rows, _ = ask(places, "NEW 0 1000")
    assert [(r["item"], r["assoc"], r["retracted"], r["unsent"]) for r in rows] == [
        (1, 0, 0, 0), (0, 2000, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1),
    ]  # fmt: skip


# ---- what it never gives
def test_nothing_of_an_unticked_chat_by_any_request(places, reader, older):
    mac = make(places, older=older)
    old = mac.say(CREW, NOW - timedelta(hours=2), f"{SECRET} before the tick")
    guids = [
        old,
        mac.say(OTHER, NOW, f"{SECRET} text", sender=f"{SECRET}@example.test"),
        mac.say(OTHER, NOW, None, body=archived(f"{SECRET} body")),
        mac.say(OTHER, NOW, None, attach=[f"image/{SECRET}"], group_title=SECRET),
        mac.say(ONE, NOW, f"{SECRET} one"),
        mac.say(CREW, NOW, "fine"),
    ]
    places.allow(ticked(CREW))
    hostile = [
        *guids, "x' OR '1'='1", "x'/**/OR/**/1=1--", f"{guids[1]}'--", "%", "*", "MSG-0000_",
    ]  # fmt: skip
    got = every_request(places, hostile)
    assert b"fine" in got
    for marker in (SECRET.encode(), SECRET.encode().hex().encode()):
        assert marker not in got
    assert ids(places) == [guids[-1]]
    for g in guids[:-1]:
        assert ask(places, f"READ {g}")[0] == []
    # ticked for later than everything: nothing at all
    places.allow(ticked(CREW, NOW + timedelta(seconds=1)))
    assert ids(places) == [] and ask(places, f"READ {guids[-1]}")[0] == []


def test_a_chat_id_that_is_sql(places, reader):
    mac = make(places)
    mac.say(OTHER, NOW, SECRET)
    places.allow(ticked("x') OR 1=1 --"), ticked('"; DROP TABLE message; --'))
    assert ids(places) == [] and ask(places, "CHECK")[1]["allowed"] == 2
    assert mac.con.execute("SELECT COUNT(*) FROM message").fetchone() == (1,)


ONE_GOOD = ticked(CREW)
BROKEN = {
    "no newline": ONE_GOOD.encode(),
    "half of a second line": f"{ONE_GOOD}\n123".encode(),
    "no id": b"123 \n",
    "no time": f" {CREW}\n".encode(),
    "negative": f"-1 {CREW}\n".encode(),
    "a fraction": f"1.5 {CREW}\n".encode(),
    "not a number": f"nan {CREW}\n".encode(),
    "too long a number": f"{'9' * 19} {CREW}\n".encode(),
    "no space": f"123{CREW}\n".encode(),
    "an empty line": f"{ONE_GOOD}\n\n".encode(),
    "a NUL": f"{ONE_GOOD}\n123 a\x00b\n".encode(),
    "a control character": f"{ONE_GOOD}\n123 a\tb\n".encode(),
    "twice": f"{ONE_GOOD}\n{ONE_GOOD}\n".encode(),
    "too long an id": f"{ONE_GOOD}\n1 {'a' * 501}\n".encode(),
    "too many lines": "".join([ONE_GOOD + "\n"] + [f"1 c{i}\n" for i in range(256)]).encode(),
    "too big": "".join([ONE_GOOD + "\n"] + [f"1 {'a' * 400}{i}\n" for i in range(200)]).encode(),
    "huge": b"1 " + b"a" * 10_000_000,
}


@pytest.mark.parametrize("content", BROKEN.values(), ids=list(BROKEN))
def test_a_malformed_allow_file_allows_nothing(places, reader, content):
    mac = make(places)
    mac.say(CREW, NOW, SECRET)
    places.allow(raw=content)
    assert ids(places) == [] and ask(places, "READ MSG-00001")[0] == []
    assert ask(places, "CHECK")[1]["allowed"] == -1


def test_an_allow_file_that_is_missing_or_not_a_plain_file_of_his(places, reader):
    mac = make(places)
    guid = mac.say(CREW, NOW, "x")

    def none() -> None:
        assert ids(places) == [] and ask(places, "CHECK")[1]["allowed"] == -1

    none()
    elsewhere = places.home / "elsewhere"
    elsewhere.write_text(ticked(CREW) + "\n")
    elsewhere.chmod(0o600)
    places.allowed.symlink_to(elsewhere)
    none()
    places.allowed.unlink()
    places.allowed.mkdir()
    none()
    places.allowed.rmdir()
    os.mkfifo(places.allowed, 0o600)
    none()  # and does not wait for a writer of the pipe
    places.allowed.unlink()
    for mode in (0o640, 0o604, 0o620):
        places.allow(ticked(CREW), mode=mode)
        none()
    # read anew at every request
    places.allow(ticked(CREW))
    assert ids(places) == [guid]
    places.allow()
    assert ids(places) == [] and ask(places, "CHECK")[1]["allowed"] == 0
    places.allow(ticked(CREW))
    assert ids(places) == [guid]
    places.folder.chmod(0o750)
    none()
    places.folder.chmod(0o700)
    assert ids(places) == [guid]


@ROOT_ONLY
def test_an_allow_file_of_another_user_allows_nothing(places, reader):
    make(places).say(CREW, NOW, "x")
    places.allow(ticked(CREW))
    os.chown(places.allowed, pwd.getpwnam("nobody").pw_uid, -1)
    assert ids(places) == [] and ask(places, "CHECK")[1]["allowed"] == -1


@ROOT_ONLY
def test_another_user_is_not_answered(places):
    """The reader runs as nobody; root can reach its socket past the file modes and is still turned away."""
    nobody = pwd.getpwnam("nobody")
    for p in (places.home, *places.home.rglob("*")):
        os.chown(p, nobody.pw_uid, nobody.pw_gid)
    running = Reader(
        places, sanitized=True, user=nobody.pw_uid, group=nobody.pw_gid, extra_groups=[]
    )
    try:
        assert running.listening, running.first
        assert raw(places, b"CHATS\n") == b""
        assert b'"end":true' in as_user(places, nobody, b"CHECK\n")
    finally:
        running.stop()
        os.chown(places.home, 0, 0)


def as_user(places: Places, user: pwd.struct_passwd, request: bytes) -> bytes:
    """`raw` from a process of another user."""
    read, write = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        try:
            os.setgroups([])
            os.setgid(user.pw_gid)
            os.setuid(user.pw_uid)
            os.write(write, raw(places, request))
        finally:
            os._exit(0)
    os.close(write)
    with os.fdopen(read, "rb") as f:
        out = f.read()
    os.waitpid(pid, 0)
    return out


# ---- the folder and the socket
@pytest.mark.parametrize("mode", [0o755, 0o710, 0o701, 0o500, 0o600])
def test_a_folder_of_the_wrong_mode_is_refused(places, mode):
    places.folder.chmod(mode)
    running = Reader(places, sanitized=True)
    assert running.first == "messages-reader: bad_folder\n" and running.process.wait(30) == 1
    places.folder.chmod(0o700)
    assert not places.socket.exists()


def test_no_folder_or_a_link_for_one_is_refused(places):
    places.folder.rmdir()
    running = Reader(places, sanitized=True)
    assert "bad_folder" in running.first and running.process.wait(30) == 1
    real = places.home / "real"
    shutil.rmtree(real, ignore_errors=True)
    real.mkdir(mode=0o700)
    places.folder.symlink_to(real)
    running = Reader(places, sanitized=True)
    assert "bad_folder" in running.first and running.process.wait(30) == 1
    assert list(real.iterdir()) == []


def test_a_socket_left_behind_is_taken_over_and_a_live_one_is_not(places):
    first = Reader(places, sanitized=True)
    assert first.listening
    second = Reader(places, sanitized=True)
    assert "no_socket" in second.first and second.process.wait(30) == 1
    assert ask(places, "CHATS")[1]["error"] == "no_database"
    first.stop()
    assert places.socket.exists()
    third = Reader(places, sanitized=True)
    assert third.listening and ask(places, "CHECK")[1]["db"] == "no_database"
    third.stop()
    places.socket.unlink()
    places.socket.write_text("not a socket")
    fourth = Reader(places, sanitized=True)
    assert "no_socket" in fourth.first and fourth.process.wait(30) == 1
    assert places.socket.read_text() == "not a socket"


# ---- hostile requests
JUNK = [
    b"", b" ", b"chats", b"CHATS ", b" CHATS", b"CHATS extra", b"HEAD 1", b"CHECK;", b"NEW", b"NEW ", b"NEW 1",
    b"NEW -1 10", b"NEW 1 -10", b"NEW +1 10", b"NEW 1 0", b"NEW 1 1001", b"NEW 1 10 10", b"NEW 1  10", b"NEW 0x1 10",
    b"NEW 1e3 10", b"NEW " + b"9" * 19 + b" 10", b"NEW 1 " + b"9" * 30, b"READ", b"READ ", b"READ a b",
    b"READ x' OR 1=1", b"READ a\tb", b"READ \x7f", b"READ " + b"a" * 201, b"DROP TABLE message", b"SELECT 1",
    b"CH\x00ATS", b"CHATS\x00", b"\x00", b"READ a\x00b", b"A" * 100_000, b"NEW " + b"1" * 1_000_000,
    b"\xff\xfe\xfd", b"CHATS\r", b"CHATS\nCHATS",
]  # fmt: skip


def test_junk_is_a_bad_request(places, reader):
    make(places).say(CREW, NOW, SECRET)
    places.allow(ticked(CREW))
    for request in JUNK:
        got = raw(places, request + b"\n")
        assert got in (b'{"error":"bad_request","version":2}\n', b""), (request[:40], got[:100])
    assert ask(places, f"NEW {'9' * 18} 1000")[0] == []  # huge but a number
    assert ids(places) == ["MSG-00001"]
    assert reader.process.poll() is None


def test_a_client_that_goes_early(places, reader):
    make(places)
    for request in (b"", b"CHA", b"NEW 0", b"x" * 511, b"x" * 512):
        with connect(places) as s:
            s.sendall(request)
    for _ in range(20):  # asks and does not wait
        with connect(places) as s:
            s.sendall(b"CHATS\n")
    assert ask(places, "CHECK")[1]["db"] == "ok"


@pytest.mark.parametrize("how", ["silent", "half", "trickle", "deaf"])
def test_a_client_that_hangs_does_not_block_for_ever(places, reader, how):
    mac = make(places)
    big = mac.say(CREW, NOW, None, body=archived("x" * 3_000_000))
    places.allow(ticked(CREW))
    stop = threading.Event()
    with connect(places) as s:
        if how == "half":
            s.sendall(b"CHA")
        if how == "deaf":  # asks for megabytes and never reads them
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            s.sendall(f"READ {big}\n".encode())
        if how == "trickle":

            def drip() -> None:
                while not stop.wait(0.4):
                    try:
                        s.sendall(b"a")
                    except OSError:
                        return

            threading.Thread(target=drip, daemon=True).start()
        began = time.monotonic()
        assert ask(places, "CHECK")[1]["db"] == "ok"
        assert time.monotonic() - began < 15
        stop.set()


def test_two_clients_at_once(places, reader):
    mac = make(places)
    mac.say(CREW, NOW, "x")
    places.allow(ticked(CREW))
    got: list[list[str]] = []
    threads = [
        threading.Thread(target=lambda: got.extend(ids(places) for _ in range(25)))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert got == [["MSG-00001"]] * 100


def test_random_input(places, reader):
    mac = make(places)
    for i in range(20):
        mac.say(CREW, NOW, f"m{i}")
    mac.say(OTHER, NOW, SECRET)
    places.allow(ticked(CREW))
    rng = random.Random(20261230)
    words = [b"NEW", b"READ", b"CHATS", b"HEAD", b"CHECK", b" ", b" ", b"0", b"1", b"999", b"'", b";", b"--", b"\n",
             b"\x00", b"MSG-00021", CREW.encode(), b"\xff", b"%s", b"%n", b"9" * 40]  # fmt: skip
    began, n = time.monotonic(), 0
    while time.monotonic() - began < 6:
        n += 1
        if rng.random() < 0.5:
            request = b"".join(rng.choices(words, k=rng.randint(1, 8)))
        else:
            request = rng.randbytes(rng.randint(0, 700))
        if n % 7 == 0:
            content = bytearray(b"".join(f"{ticked(c)}\n".encode() for c in (CREW, ONE)))
            for _ in range(rng.randint(1, 4)):
                at = rng.randrange(len(content))
                content[at : at + 1] = rng.choice([rng.randbytes(1), b"\n", b" ", b"", b"9" * 20])
            places.allow(raw=bytes(content))
        got = raw(places, request + b"\n")
        assert SECRET.encode() not in got
        for line in got.splitlines():
            json.loads(line.decode("utf-8"))
        assert reader.process.poll() is None, request
    places.allow(ticked(CREW))
    assert len(ids(places)) == 20 and n > 100


# ---- hostile content
def test_large_text_broken_utf8_and_control_characters(places, reader):
    mac = make(places)
    name = 'a"b\\c\nd\x01\x1f\u202e\U0001f600<script>'
    mac.chat("iMessage;+;odd", "+15550100004", "+15550100005", name=name)
    mac.chat("iMessage;+;long", "h" * 1000 + "@x", "+15550100006", name="n" * 5000)
    big = mac.say(CREW, NOW, "a" * 1_000_000)
    ctrl = mac.say(CREW, NOW, "\x01" * 40_000)
    blob = mac.say(CREW, NOW, None, body=archived("b" * 1_000_000))
    over = mac.say(CREW, NOW, None, body=b"z" * 4_000_001)
    broken = mac.say(CREW, NOW, "x", sender="+1")
    bad = b"ok \xff\xfe \xc0\xaf \xed\xa0\x80 \xf4\x90\x80\x80 \xe2\x82 end"
    mac.con.execute("UPDATE message SET text=CAST(? AS TEXT) WHERE guid=?", (bad, broken))
    mac.con.execute("UPDATE chat SET display_name=CAST(? AS TEXT) WHERE guid=?", (bad, OTHER))
    places.allow(ticked(CREW))
    by = {r["id"]: r for r in ask(places, "CHATS")[0]}
    assert by["iMessage;+;odd"]["name"] == name
    assert by["iMessage;+;long"]["name"] == "n" * 480
    assert max(len(h) for h in by["iMessage;+;long"]["handles"]) == 128
    assert by[OTHER]["name"].startswith("ok \ufffd") and by[OTHER]["name"].endswith(" end")
    assert ask(places, f"READ {big}")[0][0]["text"] == "a" * 32_000
    assert ask(places, f"READ {ctrl}")[0][0]["text"] == "\x01" * 32_000
    assert (
        imessage.body_text(bytes.fromhex(ask(places, f"READ {blob}")[0][0]["body"]))
        == "b" * 1_000_000
    )
    assert ask(places, f"READ {over}")[0][0]["body"] is None
    said = ask(places, f"READ {broken}")[0][0]["text"]
    assert said.startswith("ok \ufffd") and said.endswith(" end")


def test_very_many_chats_are_cut_at_a_limit(places, reader):
    mac = make(places)
    mac.con.execute("BEGIN")
    for i in range(5100):
        mac.con.execute("INSERT INTO chat(guid, style) VALUES (?, 43)", (f"c{i:05d}",))
    mac.con.execute("COMMIT")
    rows, end = ask(places, "CHATS")
    assert len(rows) == 5000 and end["more"] is True


def test_an_answer_that_is_full_still_has_its_last_line(places, reader):
    """Rows of many sizes up to the limit: the end line never falls out, or the hub would call the whole answer broken."""
    mac = make(places)
    mac.con.execute("BEGIN")
    for i in range(4500):
        mac.con.execute(
            "INSERT INTO chat(guid, style, display_name) VALUES (?, 43, ?)",
            (f"c{i:05d}" + "x" * (i % 7), "\x01" * 480),
        )
    mac.con.execute("COMMIT")
    rows, end = ask(places, "CHATS")
    assert 3000 < len(rows) < 4500 and end["more"] is True and end["end"] is True


# ---- the database
def test_the_database_that_is_not_as_it_should_be(places, reader):
    def both(code: str) -> None:
        for request in ("CHATS", "HEAD", "NEW 0 10", "READ x"):
            assert error(places, request) == code, request
        assert ask(places, "CHECK")[1]["db"] == code

    places.allow(ticked(CREW))
    both("no_database")
    assert not places.db.exists()
    places.db.write_bytes(b"")
    places.db.with_name("chat.db-wal").write_bytes(b"left here")
    both("malformed")
    assert places.db.with_name("chat.db-wal").read_bytes() == b"left here"
    places.db.with_name("chat.db-wal").unlink()
    places.db.write_bytes(b"not a database " * 500)
    both("malformed")
    places.db.unlink()
    sqlite3.connect(places.db).execute("CREATE TABLE t(x)").connection.close()
    for request in ("CHATS", "HEAD", "NEW 0 10", "READ x"):
        assert error(places, request) == "malformed"
    places.db.unlink()
    places.db.mkdir()
    both("malformed")
    places.db.rmdir()
    places.db.symlink_to(places.db)
    both("busy")


def test_a_database_that_may_not_be_read(places):
    """Full Disk Access is missing: macOS answers the open with "not permitted", as a mode of 000 does here."""
    make(places).con.close()
    user = pwd.getpwnam("nobody") if ROOT else None
    popen: dict[str, Any] = {}
    if user:
        for p in (places.home, *places.home.rglob("*")):
            os.chown(p, user.pw_uid, user.pw_gid)
        popen = {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": []}
    places.db.chmod(0)
    running = Reader(places, sanitized=True, **popen)
    try:
        assert running.listening, running.first
        got = as_user(places, user, b"HEAD\n") if user else raw(places, b"HEAD\n")
        assert got == b'{"error":"no_access","version":2}\n'
        check = as_user(places, user, b"CHECK\n") if user else raw(places, b"CHECK\n")
        assert b'"db":"no_access"' in check
    finally:
        said = running.stop()
        places.db.chmod(0o600)
        if user:
            os.chown(places.home, 0, 0)
    assert (
        said == "messages-reader: listening\nmessages-reader: no_access\n"
    )  # once, and only code words


def test_a_locked_database_is_busy(places, reader):
    mac = make(places)
    mac.say(CREW, NOW, "x")
    mac.con.execute("PRAGMA journal_mode=DELETE")
    mac.con.execute("BEGIN EXCLUSIVE")
    began = time.monotonic()
    assert error(places, "HEAD") == "busy"
    assert time.monotonic() - began < 10
    mac.con.execute("COMMIT")
    assert ask(places, "HEAD")[1]["head"] == 1


def test_a_database_that_changes_while_it_is_read(places, reader):
    mac = make(places)
    places.allow(ticked(CREW))
    stop = threading.Event()

    def write() -> None:
        n = 0
        while not stop.is_set():
            mac.say(CREW, NOW, f"w{n}")
            if n % 20 == 0:
                mac.con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            n += 1
            time.sleep(0.001)

    writer = threading.Thread(target=write)
    writer.start()
    seen, answered = 0, 0
    try:
        for _ in range(150):
            rows, end = ask(places, "NEW 0 1000")
            if "error" in end:
                assert end["error"] == "busy"
                continue
            got = [r["row"] for r in rows]
            assert got == list(range(1, len(got) + 1)) and len(got) >= min(seen, 1000)
            seen, answered = len(got), answered + 1
    finally:
        stop.set()
        writer.join(60)
    assert answered > 100 and seen > 0


# ---- it changes nothing
def _leave(places: Places, state: str) -> ChatDB:
    """The files beside chat.db as they can be found."""
    mac = make(places)
    mac.say(CREW, NOW, "kept")
    if state == "messages-running":
        return mac
    if state == "closed-cleanly":
        mac.con.close()
        assert sorted(p.name for p in places.messages.iterdir()) == ["chat.db"]
        return mac
    mac.con.execute("PRAGMA wal_autocheckpoint=0")
    mac.say(CREW, NOW, "only in the log")
    held = {p.name: p.read_bytes() for p in places.messages.iterdir()}
    mac.con.close()
    for p in places.messages.iterdir():
        p.unlink()
    for name, content in held.items():  # as a crash would leave them
        if not (state == "no-index" and name.endswith("-shm")):
            (places.messages / name).write_bytes(content)
    return mac


STATES = ["messages-running", "closed-cleanly", "after-a-crash", "no-index"]


@pytest.mark.parametrize("state", STATES)
def test_not_a_byte_changes_and_no_file_appears(places, reader, state):
    _leave(places, state)
    places.allow(ticked(CREW))
    before = snapshot(places.messages, shm=True)
    got = every_request(places, ["MSG-00001", "MSG-00002"])
    assert snapshot(places.messages, shm=True) == before
    if state == "no-index":  # reading the log would need a new file beside it
        assert b'"error":"busy"' in got and b"kept" not in got
    else:
        assert b"kept" in got
        assert (b"only in the log" in got) == (state == "after-a-crash")


@pytest.mark.parametrize("state", STATES[:3])
def test_a_folder_that_cannot_be_written_is_read_all_the_same(places, state):
    """A WAL database in a folder without write permission. Root writes anywhere, so there the reader runs as nobody."""
    _leave(places, state)
    places.allow(ticked(CREW))
    user = pwd.getpwnam("nobody") if ROOT else None
    popen: dict[str, Any] = {}
    if user:
        for p in (places.home, *places.home.rglob("*")):
            os.chown(p, user.pw_uid, user.pw_gid)
        popen = {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": []}
    before = snapshot(places.messages, shm=True)
    places.messages.chmod(0o500)
    running = Reader(places, sanitized=True, **popen)
    try:
        assert running.listening, running.first
        got = as_user(places, user, b"NEW 0 10\n") if user else raw(places, b"NEW 0 10\n")
        assert b"MSG-00001" in got, got
        assert snapshot(places.messages, shm=True) == before
    finally:
        running.stop()
        places.messages.chmod(0o700)
        if user:
            os.chown(places.home, 0, 0)
