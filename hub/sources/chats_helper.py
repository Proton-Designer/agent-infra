"""The hub's side of chats-helper (integrations/messages-reader/chats.c), root's program that writes the Messages reader's list
of allowed chats. The hub decides nothing here: it passes on the wanted list and the password he typed, and the program checks
the password itself.

THE PASSWORD goes from the form into one request on the unix socket and nowhere else: no log, no error, no audit row, no
database. What comes back is outside data: only the shapes below are taken, and an error carries our own code word."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

SOCKET = "chats.sock"  # its name in the reader's folder, fixed in the program
TIMEOUT_S = 60.0  # a set asks the reader for each new chat
MAX_ANSWER = 400_000
PASSWORD_MIN, PASSWORD_MAX = 8, 128  # as the program has them
# the SHA-256 of install.sh as reviewed (a test holds it to the file): the page's command goes on only with that one
INSTALL_SHA256 = "55b722c01a9f315f453e349f423491fc8dba9b3fb9418a2ca64d394e09732723"
_REPO = Path(__file__).resolve().parents[2]
FOLDER = _REPO / "integrations" / "messages-reader"
_CODES = frozenset(
    "bad wrong wait password unset short reader list changed write".split()
)  # what the program may say


class HelperError(Exception):
    """`code`: one of the program's, or missing | slow | rubbish. `wait`: seconds before the next try."""

    def __init__(self, code: str, wait: int = 0) -> None:
        super().__init__(code)
        self.code, self.wait = code, wait


@dataclass(frozen=True, repr=False)
class Changed:
    added: list[str]
    removed: list[str]
    unknown: list[str]  # asked for, and not in Messages


def install_command(folder: Path = FOLDER, sha: str = INSTALL_SHA256) -> str:
    """The one command for Terminal on the Mini: what install.sh prints (a test holds the two together)."""
    return (
        "sudo -k /bin/bash -pc 'set -e; umask 077; PATH=/usr/bin:/bin:/usr/sbin:/sbin; "
        'd=$(mktemp -d /var/root/messages.XXXXXX); cp "$1/install.sh" "$d/"; '
        '[ "$(shasum -a 256 <"$d/install.sh")" = "$2  -" ] || { echo "not the reviewed file"; exit 1; }; '
        f"""exec /bin/bash -p "$d/install.sh" "$1" "$3"' - '{folder}' {sha} \"\""""
    )


def _socket(folder: str) -> str:
    return os.path.join(os.path.expanduser(folder), SOCKET)


async def _ask(folder: str, request: bytes) -> list[str]:
    """One request, one connection: the lines between "OK" and "END". Raises HelperError."""
    data = bytearray()
    try:
        async with asyncio.timeout(TIMEOUT_S):
            reader, writer = await asyncio.open_unix_connection(_socket(folder))
            try:
                writer.write(request)
                writer.write_eof()  # the program acts only on a request that was closed: never on half of one
                await writer.drain()
                while chunk := await reader.read(65536):
                    data += chunk
                    if len(data) > MAX_ANSWER:
                        raise HelperError("rubbish")
            finally:
                writer.close()
    except TimeoutError:
        raise HelperError("slow") from None
    except (OSError, ValueError):
        raise HelperError("missing") from None
    try:
        lines = data.decode("utf-8").split("\n")
    except UnicodeDecodeError:
        raise HelperError("rubbish") from None
    if len(lines) >= 3 and lines[0] == "OK" and lines[-2:] == ["END", ""]:
        return lines[1:-2]
    words = lines[0].split(" ")
    if lines[1:] == [""] and len(words) in (2, 3) and words[0] == "ERR" and words[1] in _CODES:
        wait = words[2] if len(words) == 3 else "0"
        if wait.isascii() and wait.isdigit() and len(wait) < 7:
            raise HelperError(words[1], int(wait))
    raise HelperError("rubbish")


def _line(value: str) -> str:
    """Nothing that would end its line and start another."""
    if any(c in value for c in "\r\n\0"):
        raise HelperError("bad")
    return value + "\n"


async def ping(folder: str) -> bool:
    try:
        return await _ask(folder, b"PING\n") == []
    except HelperError:
        return False


async def set_list(folder: str, password: str, ids: Sequence[str]) -> Changed:
    """The whole wanted list. The password counts only when a chat is added."""
    if len(password.encode("utf-8", "replace")) > PASSWORD_MAX:
        raise HelperError("wrong")
    text = f"SET {len(ids)}\n" + _line(password) + "".join(map(_line, ids))
    got = await _ask(folder, text.encode("utf-8", "replace"))
    out: dict[str, list[str]] = {"+": [], "-": [], "?": []}
    for x in got:
        if x[:1] not in out or len(x) < 2:
            raise HelperError("rubbish")
        out[x[0]].append(x[1:])
    if not set(out["+"] + out["?"]) <= set(ids) or set(out["-"]) & set(ids):
        raise HelperError("rubbish")  # it speaks of other chats than were asked about
    return Changed(out["+"], out["-"], out["?"])


async def set_password(folder: str, old: str, new: str) -> None:
    if len(old.encode("utf-8", "replace")) > PASSWORD_MAX:
        raise HelperError("wrong")
    if not PASSWORD_MIN <= len(new.encode("utf-8", "replace")) <= PASSWORD_MAX:
        raise HelperError("short")
    if await _ask(folder, ("PASS\n" + _line(old) + _line(new)).encode("utf-8", "replace")) != []:
        raise HelperError("rubbish")
