"""chats-helper (integrations/messages-reader/chats.c), root's program behind the console's chat list: the password and its
waits, only fewer without one, unknown chats, half a request, a list that cannot be written, and the hub's side of it
(hub/sources/chats_helper.py). Built with the sanitizers; root is played by the user who runs the tests."""

from __future__ import annotations

import asyncio
import os
import pty
import select
import socket
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from hub.sources import chats_helper
from tests.sources.chatdb import ChatDB
from tests.sources.reader import FOLDER, Helper, Places, Reader, binary, fresh

CREW, OTHER, ONE = "iMessage;+;chat1", "iMessage;+;chat2", "iMessage;-;+15550100009"
WORD = "correct horse battery"


@pytest.fixture
def places() -> Places:
    return fresh()


@pytest.fixture
def mac(places: Places) -> Iterator[tuple[Reader, Helper]]:
    places.allow()
    reader = Reader(places, sanitized=True)
    made = ChatDB(places.db)
    made.chat(CREW, "+15550100001", name="Crew")
    made.chat(OTHER, "+15550100002", "+15550100003", name="Other people")
    made.chat(ONE, "+15550100009")
    places.set_password(WORD)
    helper = Helper(places, sanitized=True)
    assert helper.listening, helper.first
    yield reader, helper
    helper.stop()
    reader.stop()


def ask(places: Places, request: bytes, *, end: bool = True) -> bytes:
    out = bytearray()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(30)
        s.connect(str(places.helper))
        s.sendall(request)
        if end:
            s.shutdown(socket.SHUT_WR)
        while chunk := s.recv(65536):
            out += chunk
    return bytes(out)


def set_(places: Places, password: str, *ids: str) -> bytes:
    return ask(places, "".join(f"{x}\n" for x in (f"SET {len(ids)}", password, *ids)).encode())


def listed(places: Places) -> dict[str, int]:
    out = {}
    for x in places.allowed.read_text().splitlines():
        since, _, chat_id = x.partition(" ")
        out[chat_id] = int(since)
    return out


def test_the_right_password_adds_from_now_on_and_writes_nothing_else(places, mac):
    places.allow(f"5 {OTHER}")
    start = time.time() * 1e6
    got = set_(places, WORD, CREW, OTHER)
    assert got == f"OK\n+{CREW}\nEND\n".encode()
    now = listed(places)
    assert now[OTHER] == 5 and start <= now[CREW] <= time.time() * 1e6
    assert places.allowed.stat().st_mode & 0o777 == 0o644 and not places.tries.exists()
    assert sorted(p.name for p in places.folder.iterdir()) == [
        "allowed", "chats.sock", "password", "reader.sock",
    ]  # fmt: skip
    said = mac[1].stop()
    assert WORD not in said and CREW not in said and "written" in said


def test_fewer_chats_need_no_password_and_more_do(places, mac):
    places.allow(f"5 {OTHER}", f"6 {CREW}")
    assert set_(places, "", OTHER) == f"OK\n-{CREW}\nEND\n".encode()
    assert listed(places) == {OTHER: 5}
    held = places.allowed.read_bytes()
    assert set_(places, "", OTHER, CREW) == b"ERR password\n"
    # one taken off and one put on is more, not fewer
    assert set_(places, "", CREW) == b"ERR password\n"
    assert places.allowed.read_bytes() == held and not places.tries.exists()
    assert set_(places, "") == f"OK\n-{OTHER}\nEND\n".encode()
    assert places.allowed.read_bytes() == b""


def test_wrong_passwords_wait_longer_each_time_and_a_restart_changes_nothing(places, mac):
    reader, helper = mac
    assert set_(places, "nope nope", CREW) == b"ERR wrong\n"
    assert set_(places, "nope nope", CREW) == b"ERR wrong\n"
    assert set_(places, "nope nope", CREW) == b"ERR wrong 30\n"
    assert set_(places, WORD, CREW).startswith(b"ERR wait ")  # the right one waits too
    assert places.allowed.read_bytes() == b""
    assert (
        places.tries.read_text().startswith("3 ") and places.tries.stat().st_mode & 0o777 == 0o600
    )
    helper.stop()
    again = Helper(places, sanitized=True)
    try:
        assert set_(places, WORD, CREW).startswith(b"ERR wait ")
        for wrong, wait in ((3, 60), (4, 120), (20, 900), (1000, 900)):
            places.tries.write_text(f"{wrong} 0\n")  # long ago
            assert set_(places, "nope nope", CREW) == f"ERR wrong {wait}\n".encode()
        places.tries.write_text(f"3 {int(time.time()) + 10_000}\n")  # the clock went back
        assert set_(places, WORD, CREW) == b"ERR wait 30\n"
        places.tries.write_text("3 0\n")
        assert set_(places, WORD, CREW).startswith(b"OK\n") and not places.tries.exists()
        for bad in ("many\n", "-1 0\n", ""):
            places.tries.write_text(bad)
            assert set_(places, WORD, CREW, ONE) == b"ERR list\n"
    finally:
        again.stop()


def test_without_a_password_file_that_counts_nothing_is_added(places, mac):
    places.password.chmod(0o644)
    assert set_(places, WORD, CREW) == b"ERR unset\n"
    places.password.unlink()
    assert set_(places, WORD, CREW) == b"ERR unset\n"
    assert places.allowed.read_bytes() == b""


def test_a_chat_that_is_not_in_messages_is_left_out(places, mac):
    got = set_(places, WORD, CREW, "iMessage;+;nobody")
    assert got == f"OK\n+{CREW}\n?iMessage;+;nobody\nEND\n".encode() and list(listed(places)) == [
        CREW
    ]


def test_no_reader_no_addition(places, mac):
    mac[0].stop()
    places.socket.unlink(missing_ok=True)
    assert set_(places, WORD, CREW) == b"ERR reader\n" and places.allowed.read_bytes() == b""


@pytest.mark.parametrize(
    "request_",
    [
        b"", b"SET 1\n\n", b"SET 2\n\niMessage;+;chat1\n", b"SET 1\n\niMessage;+;chat1",
        b"SET 0\n\nmore\n", b"SET -1\n\n", b"SET 257\n\n", b"SET x\n\n", b"SET 2\n\na\na\n",
        b"SET 1\n\na\x01\n", b"SET 0\n\n\0", b"PASS\nold\n", b"PING\nmore\n", b"WRITE\n",
    ],
)  # fmt: skip
def test_half_a_request_or_a_bad_one_changes_nothing(places, mac, request_):
    places.allow(f"5 {OTHER}")
    held = places.allowed.read_bytes()
    assert ask(places, request_) == b"ERR bad\n"
    assert places.allowed.read_bytes() == held


def test_a_request_never_closed_is_not_acted_on(places, mac):
    places.allow(f"5 {OTHER}")
    assert ask(places, b"SET 0\n\n", end=False) == b"ERR bad\n"
    assert listed(places) == {OTHER: 5}


def test_a_list_that_cannot_be_written_stays_as_it_was(places, mac):
    places.allow(f"5 {OTHER}")
    (places.folder / "allowed.new").mkdir()  # the new one cannot be made
    assert set_(places, "") == b"ERR write\n"
    assert listed(places) == {OTHER: 5}
    (places.folder / "allowed.new").rmdir()
    (places.folder / "allowed.new").write_text("half a li")  # one left behind by a crash
    assert set_(places, "").startswith(b"OK\n") and places.allowed.read_bytes() == b""


def test_a_folder_others_can_write_counts_for_nothing(places, mac):
    places.folder.chmod(0o777)
    assert set_(places, "") == b"ERR list\n"


def test_the_password_is_changed_with_the_old_one(places, mac):
    assert ask(places, f"PASS\n{WORD}\nshort\n".encode()) == b"ERR short\n"
    assert ask(places, b"PASS\nnot the one\nanother long one\n") == b"ERR wrong\n"
    assert ask(places, f"PASS\n{WORD}\nanother long one\n".encode()) == b"OK\nEND\n"
    assert set_(places, WORD, CREW) == b"ERR wrong\n"
    assert set_(places, "another long one", CREW).startswith(b"OK\n")
    assert "another" not in places.password.read_text()


def chosen(places: Places, *typed: str) -> tuple[str, int]:
    """set-password on a terminal of its own, answered question by question."""
    tool = str(binary(True, "chats.c"))
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(tool, [tool, "set-password"])
    out, asked, left, end = b"", 0, list(typed), time.monotonic() + 60
    try:
        while time.monotonic() < end:
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            try:
                got = os.read(fd, 65536)
            except OSError:
                break
            if not got:
                break
            out += got
            questions = out.count(b"Messages password: ") + out.count(b"The same again: ")
            if questions > asked and left:
                asked += 1
                time.sleep(0.05)  # the echo is off before the question is written
                os.write(fd, f"{left.pop(0)}\n".encode())
            elif questions > asked:
                os.write(fd, b"\x04")
                asked += 1
    finally:
        os.close(fd)
        _, status = os.waitpid(pid, 0)
    return out.decode("utf-8", "replace"), os.waitstatus_to_exitcode(status)


def test_choosing_the_password_on_the_terminal(places):
    places.tries.write_text("9 0\n")
    said, code = chosen(places, "first long one", "not the same", "tiny", "tiny", WORD, WORD)
    assert code == 0 and "The password is set." in said
    assert "not the same." in said and "It needs 8 to 128" in said
    assert WORD not in said and "first long one" not in said  # no echo
    assert places.password.stat().st_mode & 0o777 == 0o600 and not places.tries.exists()
    helper = Helper(places, sanitized=True)
    try:
        assert ask(places, f"PASS\n{WORD}\nanother long one\n".encode()) == b"OK\nEND\n"
    finally:
        helper.stop()


def test_giving_up_at_the_question_sets_nothing(places):
    said, code = chosen(places)
    assert code == 1 and "No password was set." in said and not places.password.exists()


# ---- the hub's side ---------------------------------------------------------------------------------
async def test_the_hub_passes_on_and_takes_only_known_answers(places, mac):
    folder = str(places.folder)
    assert await chats_helper.ping(folder)
    did = await chats_helper.set_list(folder, WORD, [CREW])
    assert (did.added, did.removed, did.unknown) == ([CREW], [], [])
    with pytest.raises(chats_helper.HelperError) as wrong:
        await chats_helper.set_list(folder, "nope nope", [CREW, ONE])
    assert (wrong.value.code, wrong.value.wait) == ("wrong", 0)
    for password, ids in ((f"x\n{ONE}", [CREW]), ("x", [f"a\n{ONE}"])):
        with pytest.raises(chats_helper.HelperError, match="bad"):
            await chats_helper.set_list(folder, password, ids)  # no line can be smuggled in


async def test_a_helper_that_is_not_there(places):
    assert not await chats_helper.ping(str(places.folder))
    with pytest.raises(chats_helper.HelperError, match="missing"):
        await chats_helper.set_list(str(places.folder), WORD, [CREW])


@pytest.mark.parametrize(
    "answer",
    [
        b"", b"OK\n", b"OK\nEND", b"hello\n", b"ERR\n", b"ERR secret words\n", b"ERR wait soon\n",
        b"OK\n+iMessage;+;not-asked\nEND\n", b"OK\n-iMessage;+;chat1\nEND\n", b"OK\n*x\nEND\n", b"\xff\n",
    ],
)  # fmt: skip
async def test_a_helper_that_answers_rubbish(places, answer):
    async def reply(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read()
        writer.write(answer)
        writer.close()

    server = await asyncio.start_unix_server(reply, str(places.helper))
    async with server:
        with pytest.raises(chats_helper.HelperError) as got:
            await chats_helper.set_list(str(places.folder), WORD, [CREW])
    assert got.value.code == "rubbish" and WORD not in f"{got.value!r}"


def test_the_reader_is_not_touched():
    """messages-reader holds Full Disk Access: nothing of it may change with the helper."""
    assert "list.h" not in (FOLDER / "reader.c").read_text() + (FOLDER / "locked.h").read_text()


@pytest.mark.guard
def test_the_page_shows_the_command_install_sh_prints():
    import hashlib
    import subprocess

    install = Path(FOLDER / "install.sh")
    assert chats_helper.INSTALL_SHA256 == hashlib.sha256(install.read_bytes()).hexdigest()
    said = subprocess.run(
        ["/bin/bash", str(install)], capture_output=True, text=True, timeout=60, check=True
    ).stdout
    [line] = [x for x in said.splitlines() if x.startswith("sudo ")]
    want = chats_helper.install_command()
    if not os.path.exists("/var/root"):
        pytest.skip("install.sh names the root home of macOS")
    assert line == want
