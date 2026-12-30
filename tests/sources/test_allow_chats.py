"""allow-chats (integrations/messages-reader/allow.c), the command he runs with sudo: a hostile wish, the names it shows, the yes,
and that what is written is what was shown. Built with the sanitizers; root is played by the user who runs the tests."""

from __future__ import annotations

import os
import pty
import re
import select
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

import pytest

from tests.sources.chatdb import ChatDB
from tests.sources.reader import FOLDER, Places, Reader, binary, fresh, raw

CREW, OTHER, ONE = "iMessage;+;chat1", "iMessage;+;chat2", "iMessage;-;+15550100009"
ASKS = b"Type yes or no: "


@dataclass
class Run:
    said: str
    code: int


def run(
    places: Places, answer: bytes | None = b"yes\n", *, before: Callable[[], object] | None = None,
    root: int | None = None, early: bytes = b"",
) -> Run:  # fmt: skip
    """On a terminal of its own. `before` happens after the change was shown and before the answer."""
    tool = str(binary(True, "allow.c", root))
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(tool, [tool])
    out, answered, end = b"", False, time.monotonic() + 60
    if early:
        os.write(fd, early)
    try:
        while time.monotonic() < end:
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            try:
                got = os.read(fd, 65536)
            except OSError:  # Linux: the other side closed
                break
            if not got:
                break
            out += got
            if ASKS in out and not answered:
                answered = True
                if before:
                    before()
                os.write(fd, answer if answer is not None else b"\x04")
    finally:
        os.close(fd)
        _, status = os.waitpid(pid, 0)
    said = out.decode("utf-8", "replace").replace("\r\n", "\n")
    assert "Sanitizer" not in said and "runtime error" not in said, said
    return Run(said, os.waitstatus_to_exitcode(status))


@pytest.fixture
def places() -> Places:
    return fresh()


@pytest.fixture
def mac(places: Places) -> Iterator[ChatDB]:
    reader = Reader(places, sanitized=True)
    made = ChatDB(places.db)
    made.chat(CREW, "+15550100001", "bo@example.test", name="Crew")
    made.chat(OTHER, "+15550100002", "+15550100003", name="Other people")
    made.chat(ONE, "+15550100009")
    yield made
    reader.stop()


def wish(places: Places, content: bytes | str) -> None:
    places.wish.parent.mkdir(parents=True, exist_ok=True)
    places.wish.unlink(missing_ok=True)
    places.wish.write_bytes(content.encode() if isinstance(content, str) else content)
    places.wish.chmod(0o600)


def listed(places: Places) -> dict[str, int]:
    out = {}
    for x in places.allowed.read_text().splitlines():
        since, _, chat_id = x.partition(" ")
        out[chat_id] = int(since)
    return out


def test_it_shows_the_change_by_name_and_writes_it(places, mac):
    places.allow(f"5 {OTHER}", "7 iMessage;+;gone")
    wish(places, f"{ONE}\n{CREW}\n{OTHER}\n")
    start = time.time() * 1e6
    r = run(places)
    assert r.code == 0, r.said
    added, removed = r.said.split("REMOVED:")
    assert '+ "Crew", 2 other people: +15550100001, bo@example.test\n' in added
    assert "+ no name, 1 other person: +15550100009\n" in added and "Other" not in r.said
    assert "its name cannot be looked up: iMessage;+;gone" in removed
    assert "2 added, 1 removed, 1 as before." in r.said and "3 chats are allowed" in r.said
    now = listed(places)
    assert set(now) == {CREW, ONE, OTHER} and now[OTHER] == 5  # the one that stays keeps its time
    assert now[CREW] == now[ONE] and start <= now[CREW] <= time.time() * 1e6
    st = places.allowed.stat()
    assert st.st_mode & 0o777 == 0o644 and st.st_uid == os.getuid()
    assert sorted(p.name for p in places.folder.iterdir()) == ["allowed", "reader.sock"]
    assert b'"allowed":3' in raw(places, b"CHECK\n")  # and the reader takes it
    again = run(places)
    assert again.code == 0 and "nothing to change" in again.said and "Type yes" not in again.said


@pytest.mark.parametrize(
    "answer", [b"no\n", b"y\n", b"YES\n", b" yes\n", b"yes please\n", b"\n", None]
)
def test_anything_but_yes_changes_nothing(places, mac, answer):
    wish(places, f"{CREW}\n")
    places.allow(f"5 {OTHER}")
    held = places.allowed.read_bytes()
    r = run(places, answer)
    assert r.code == 1 and "Nothing was changed." in r.said and places.allowed.read_bytes() == held


def test_an_answer_typed_before_the_question_does_not_count(places, mac):
    wish(places, f"{CREW}\n")
    places.allow()
    r = run(places, b"no\n", early=b"yes\n")
    assert r.code == 1 and places.allowed.read_bytes() == b""


def test_a_wish_changed_after_it_was_shown_changes_nothing_of_it(places, mac):
    wish(places, f"{CREW}\n")
    places.allow()
    r = run(places, before=lambda: wish(places, f"{CREW}\n{ONE}\n{OTHER}\n"))
    assert r.code == 0 and set(listed(places)) == {CREW}


def test_a_list_changed_after_it_was_shown_stops_it(places, mac):
    wish(places, f"{CREW}\n")
    places.allow()
    r = run(places, before=lambda: places.allow(f"9 {ONE}"))
    assert r.code == 1 and "changed while you were reading" in r.said
    assert listed(places) == {ONE: 9}


def test_the_moment_comes_from_here_and_not_from_the_wish(places, mac):
    wish(places, f"1 {CREW}\n")  # as if it could say since when: then it is no chat's id
    places.allow()
    r = run(places, b"yes\n")
    assert "not in Messages: left out" in r.said and places.allowed.read_bytes() == b""
    places.allow(f"5 {CREW}")
    wish(places, "")
    assert run(places).code == 0 and listed(places) == {}
    wish(places, f"{CREW}\n")
    before = time.time() * 1e6
    assert run(places).code == 0 and listed(places)[CREW] >= before  # not its old time again


BAD = {
    "no newline": CREW.encode(),
    "an empty line": f"{CREW}\n\n".encode(),
    "a NUL": f"{CREW}\nx\x00y\n".encode(),
    "an escape": f"{CREW}\n\x1b[2Jx\n".encode(),
    "a return": f"{CREW}\rx\n".encode(),
    "broken utf-8": f"{CREW}\n".encode() + b"\xff\n",
    "twice": f"{CREW}\n{CREW}\n".encode(),
    "too long an id": b"a" * 501 + b"\n",
    "too many": "".join(f"c{i}\n" for i in range(257)).encode(),
    "too big": b"a" * 70_000,
}


@pytest.mark.parametrize("content", BAD.values(), ids=list(BAD))
def test_a_wish_that_is_not_as_it_must_be_is_refused(places, mac, content):
    places.allow(f"5 {OTHER}")
    wish(places, content)
    r = run(places)
    assert r.code == 1 and "not as it must be" in r.said and "Type yes" not in r.said
    assert "\x1b" not in r.said and listed(places) == {OTHER: 5}


def test_a_wish_that_is_no_plain_file_is_refused(places, mac):
    places.allow()
    secret = places.home / "secret"
    secret.write_text("KINGFISHER\n")
    assert run(places).code == 1  # none
    places.wish.parent.mkdir(parents=True)
    places.wish.symlink_to(secret)
    r = run(places)
    assert r.code == 1 and "KINGFISHER" not in r.said
    places.wish.unlink()
    os.mkfifo(places.wish)
    assert run(places).code == 1  # and does not wait
    places.wish.unlink()
    places.wish.mkdir()
    assert run(places).code == 1


@pytest.mark.parametrize("step", ["", "Library", "Library/agent-infra-messages"])
def test_a_folder_that_is_not_roots_alone_is_refused(places, mac, step):
    wish(places, f"{CREW}\n")
    places.allow()
    (places.home / step).chmod(0o775)
    r = run(places)
    (places.home / step).chmod(0o755)
    assert r.code == 1 and "not root's alone" in r.said and places.allowed.read_bytes() == b""


def test_a_link_for_the_folder_is_refused(places, mac):
    wish(places, f"{CREW}\n")
    aside = places.folder.with_name("aside")
    places.folder.rename(aside)
    places.folder.symlink_to(aside)
    r = run(places)
    assert r.code == 1 and "not root's alone" in r.said and not (aside / "allowed").exists()


def test_a_list_that_does_not_count_is_written_anew(places, mac):
    wish(places, f"{CREW}\n")
    elsewhere = places.home / "elsewhere"
    elsewhere.write_text("keep")
    places.allowed.symlink_to(elsewhere)
    r = run(places)
    assert r.code == 0 and "written anew" in r.said and set(listed(places)) == {CREW}
    assert elsewhere.read_text() == "keep" and not places.allowed.is_symlink()
    places.allow(f"5 {OTHER}", mode=0o666)
    r = run(places)
    assert r.code == 0 and "written anew" in r.said and set(listed(places)) == {CREW}


def test_without_root_it_does_nothing(places, mac):
    wish(places, f"{CREW}\n")
    r = run(places, root=os.getuid() + 1)
    assert r.code == 2 and "run it with sudo" in r.said and not places.allowed.exists()


def test_it_needs_a_terminal_and_takes_no_argument(places, mac):
    wish(places, f"{CREW}\n")
    tool = str(binary(True, "allow.c"))
    r = subprocess.run([tool], input="yes\n", capture_output=True, text=True, start_new_session=True, timeout=30)  # fmt: skip
    assert r.returncode == 1 and "Terminal window" in r.stderr and not places.allowed.exists()
    for args in (["--yes"], [str(places.wish)], ["--version", "x"]):
        r = subprocess.run([tool, *args], capture_output=True, text=True, timeout=30)
        assert r.returncode == 2 and not places.allowed.exists()


def test_without_the_reader_nothing_is_added_and_all_can_be_taken_off(places):
    wish(places, f"{CREW}\n")
    places.allow()
    r = run(places)
    assert r.code == 1 and "did not give the name" in r.said and places.allowed.read_bytes() == b""
    places.allow(f"5 {CREW}", f"6 {ONE}")
    r = run(places)  # one goes: that needs no name
    assert r.code == 0 and f"cannot be looked up: {ONE}" in r.said and listed(places) == {CREW: 5}


NAMES = {
    "\x1b[2J\x1b[Hall fine": "<U+001B>[2J<U+001B>[Hall fine",
    "line\nREMOVED:\r": "line<U+000A>REMOVED:<U+000D>",
    "abc\u202edcba": "abc<U+202E>dcba",
    "a\u200bb\u2066c\ufeff": "a<U+200B>b<U+2066>c<U+FEFF>",
    "c1 \x9b2J": "c1 <U+009B>2J",
    "tag \U000e0041": "tag <U+E0041>",
    "x" + " " * 200 + "- y": "x - y",
    'quote", 1 other person <U+202E>': '\\"',
    "n" * 300: "n" * 60 + "...",
    "Zoë 家族 🎉": "Zoë 家族 🎉",
}


@pytest.mark.parametrize(("name", "shown"), NAMES.items(), ids=range(len(NAMES)))
def test_what_a_chat_is_called_cannot_change_the_picture(places, mac, name, shown):
    mac.chat("iMessage;+;evil", "\x1b[8m+1555\u202e", name=name)
    wish(places, "iMessage;+;evil\n")
    places.allow()
    r = run(places)
    [line] = [x for x in r.said.splitlines() if x.startswith("  + ")]
    assert shown in line and "<U+001B>[8m+1555<U+202E>" in line
    assert (
        re.search(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]", r.said)
        is None
    )


def test_the_names_are_messages_own_whatever_the_wish_file_holds_beside(places, mac):
    """An id that looks like another chat's name is shown by the name Messages has."""
    mac.chat("Crew", "+15550100666", name="Not the crew")
    wish(places, "Crew\n")
    places.allow()
    r = run(places, b"no\n")
    assert '+ "Not the crew", 1 other person: +15550100666' in r.said


def test_it_asks_for_nothing_of_the_environment_but_who_ran_sudo():
    source = (FOLDER / "allow.c").read_text()
    assert re.findall(r"getenv\((.*?)\)", source) == ['"SUDO_UID"']
    assert not re.search(r"\b(system|popen|exec\w*|posix_spawn\w*)\s*\(", source)
