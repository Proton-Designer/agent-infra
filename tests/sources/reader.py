"""The Messages reader (integrations/messages-reader/reader.c) for tests: compiled once per session with a made-up home
folder built in (TEST_BASE), started for one test at a time, and asked over its socket."""

from __future__ import annotations

import atexit
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[2] / "integrations" / "messages-reader" / "reader.c"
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
def binary(sanitized: bool = False) -> Path:
    cc = compiler()
    if cc is None:
        pytest.skip("no C compiler on this machine: the Messages reader cannot be built")
    out = _temporary("mr-bin-") / "messages-reader"
    out.parent.chmod(0o755)
    flags = [*STRICT, *(SANITIZE if sanitized else ["-O2"])]
    made = subprocess.run(
        [cc, *flags, f'-DTEST_BASE="{home()}"', "-o", str(out), str(SOURCE), "-lsqlite3"],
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
        return self.home / "Library" / "Application Support" / "agent-infra" / "messages-reader"

    @property
    def socket(self) -> Path:
        return self.folder / "reader.sock"

    @property
    def allowed(self) -> Path:
        return self.folder / "allowed"

    def allow(self, *lines: str, raw: bytes | None = None, mode: int = 0o600) -> None:
        self.allowed.unlink(missing_ok=True)
        self.allowed.write_bytes(
            raw if raw is not None else "".join(f"{x}\n" for x in lines).encode()
        )
        self.allowed.chmod(mode)


def fresh() -> Places:
    """An empty Messages folder and an empty folder of the reader, mode 0700."""
    places = Places(home())
    if (places.home / "Library").exists():
        for path in (places.messages, places.folder):
            if path.is_dir() and not path.is_symlink():
                path.chmod(0o700)
        shutil.rmtree(places.home / "Library")
    places.messages.mkdir(parents=True)
    places.folder.mkdir(parents=True)
    places.folder.chmod(0o700)
    return places


class Reader:
    """One running reader."""

    def __init__(self, places: Places, *, sanitized: bool = False, **popen: object) -> None:
        self.places, self.sanitized = places, sanitized
        self.process = subprocess.Popen(  # pyright: ignore[reportCallIssue]
            [str(binary(sanitized))], stderr=subprocess.PIPE, stdout=subprocess.DEVNULL, **popen,  # pyright: ignore[reportArgumentType]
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
