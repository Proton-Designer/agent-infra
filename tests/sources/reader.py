"""The Messages reader (integrations/messages-reader/reader.c) for tests: compiled once per session with a made-up home
folder built in (TEST_BASE, which also stands for "/"), started for one test at a time, and asked over its socket. Root is
played by the user who runs the tests (TEST_ROOT_UID)."""

from __future__ import annotations

import atexit
import hashlib
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import cache
from pathlib import Path

import pytest

FOLDER = Path(__file__).resolve().parents[2] / "integrations" / "messages-reader"
SOURCE = FOLDER / "reader.c"
STRICT = ["-std=c11", "-Wall", "-Wextra", "-Werror"]
SANITIZE = ["-g", "-fsanitize=address,undefined", "-fno-sanitize-recover=all"]


def _temporary(prefix: str) -> Path:
    """A folder of this session in /tmp, removed when it ends."""
    made = Path(tempfile.mkdtemp(prefix=prefix, dir="/tmp")).resolve()
    atexit.register(shutil.rmtree, made, ignore_errors=True)
    return made


def compiler() -> str | None:
    return shutil.which("cc") or shutil.which("gcc") or shutil.which("clang")


@cache
def home() -> Path:
    """The made-up home folder built into the test binaries. Short, as a socket path has to be, and with characters that a
    database URI must escape."""
    return _temporary("mr ?#%20-")


@cache
def binary(sanitized: bool = False, source: str = "reader.c", root: int | None = None) -> Path:
    cc = compiler()
    if cc is None:
        pytest.skip("no C compiler on this machine: the Messages reader cannot be built")
    out = _temporary("mr-bin-") / "messages-reader"
    out.parent.chmod(0o755)
    flags = [*STRICT, *(SANITIZE if sanitized else ["-O2"])]
    made = subprocess.run(
        [cc, *flags, f'-DTEST_BASE="{home()}"', f"-DTEST_ROOT_UID={os.getuid() if root is None else root}",
         "-o", str(out), str(FOLDER / source), "-lsqlite3",
         *(["-lcrypto"] if source == "chats.c" and sys.platform != "darwin" else [])],
        capture_output=True, text=True, timeout=180,
    )  # fmt: skip
    assert made.returncode == 0, made.stderr
    return out


@dataclass(frozen=True)
class Places:
    home: Path

    @property
    def messages(self) -> Path:
        return self.home / "Library" / "Messages"

    @property
    def db(self) -> Path:
        return self.messages / "chat.db"

    @property
    def folder(self) -> Path:
        return self.home / "Library" / "agent-infra-messages"

    @property
    def wish(self) -> Path:
        return self.home / "Library" / "Application Support" / "agent-infra" / "messages-wish"

    @property
    def socket(self) -> Path:
        return self.folder / "reader.sock"

    @property
    def allowed(self) -> Path:
        return self.folder / "allowed"

    def allow(self, *lines: str, raw: bytes | None = None, mode: int = 0o644) -> None:
        self.allowed.unlink(missing_ok=True)
        self.allowed.write_bytes(
            raw if raw is not None else "".join(f"{x}\n" for x in lines).encode()
        )
        self.allowed.chmod(mode)

    @property
    def helper(self) -> Path:
        return self.folder / "chats.sock"

    @property
    def password(self) -> Path:
        return self.folder / "password"

    @property
    def tries(self) -> Path:
        return self.folder / "tries"

    def set_password(self, password: str, rounds: int = 1000) -> None:
        """What install.sh's question leaves behind."""
        salt = os.urandom(16)
        kept = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds, 32)
        self.password.unlink(missing_ok=True)
        self.password.write_text(f"{rounds} {salt.hex()} {kept.hex()}\n")
        self.password.chmod(0o600)

    def approve(self, at: datetime) -> None:
        """What he does with allow-chats: the wish becomes the list, a new chat from now on."""
        had = {}
        if self.allowed.exists():
            for x in self.allowed.read_text().splitlines():
                since, _, chat_id = x.partition(" ")
                had[chat_id] = since
        wished = self.wish.read_text().splitlines() if self.wish.exists() else []
        self.allow(*(f"{had.get(i, round(at.timestamp() * 1e6))} {i}" for i in wished))


def fresh() -> Places:
    """An empty Messages folder and an empty folder of the reader, both as on the Mac."""
    places = Places(home())
    if (places.home / "Library").exists():
        for path in (places.messages, places.folder):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        shutil.rmtree(places.home / "Library")
    places.messages.mkdir(parents=True)
    places.folder.mkdir(parents=True)
    for path in (places.home, places.home / "Library", places.folder):
        path.chmod(0o755)
    return places


class Reader:
    """One running reader."""

    def __init__(
        self, places: Places, *, sanitized: bool = False, root: int | None = None, **popen: object
    ) -> None:
        self.places, self.sanitized = places, sanitized
        self.process = subprocess.Popen(  # pyright: ignore[reportCallIssue]
            [str(binary(sanitized, root=root))], stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, **popen,  # pyright: ignore[reportArgumentType]
        )  # fmt: skip
        assert self.process.stderr
        self.first = self.process.stderr.readline().decode()
        self.said = ""

    @property
    def listening(self) -> bool:
        return "listening" in self.first

    def stop(self) -> str:
        """What it logged. A finding of the sanitizers fails the test."""
        if self.process.returncode is None:
            died = self.process.poll()
            self.process.kill()
            _, rest = self.process.communicate(timeout=30)
            self.said = self.first + rest.decode("utf-8", "replace")
            assert not self.listening or died is None, (
                f"the reader ended by itself ({died}): {self.said}"
            )
            assert "Sanitizer" not in self.said and "runtime error" not in self.said, self.said
        return self.said


class Helper(Reader):
    """One running chats-helper."""

    def __init__(self, places: Places, *, sanitized: bool = False) -> None:
        self.places, self.sanitized = places, sanitized
        self.process = subprocess.Popen(
            [str(binary(sanitized, "chats.c"))], stderr=subprocess.PIPE, stdout=subprocess.DEVNULL
        )
        assert self.process.stderr
        self.first = self.process.stderr.readline().decode()
        self.said = ""


def connect(places: Places, timeout: float = 30) -> socket.socket:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(str(places.socket))
    return s


def raw(places: Places, request: bytes, *, end: bool = True) -> bytes:
    """Everything the reader answers to these bytes."""
    out = bytearray()
    with connect(places) as s:
        try:
            s.sendall(request)
            if end:
                s.shutdown(socket.SHUT_WR)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass  # it answered and closed before all was sent
        try:
            while chunk := s.recv(65536):
                out += chunk
        except ConnectionResetError:
            pass
    return bytes(out)


@pytest.fixture
def places() -> Iterator[Places]:
    yield fresh()


@pytest.fixture
def reader(places: Places) -> Iterator[Reader]:
    running = Reader(places)
    assert running.listening, running.first
    yield running
    running.stop()
