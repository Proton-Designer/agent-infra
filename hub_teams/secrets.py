"""Where member tokens live on the host: on a Mac the Keychain item `agent-hub-team`, account = agent id (docs/80 §4.2); anywhere
else one file per agent (0600, in a 0700 folder, both this user's) under the supervisor's state folder. A Mac never falls back to
files. Never in the repo or the team dir, never logged. `FakeStore` is for tests (an in-memory dict).

`python3 -I secrets.py FOLDER AGENT` prints one token from its file: launch.sh reads it that way, so the shell and the supervisor
refuse the same files. Standard library only."""

from __future__ import annotations

import contextlib
import os
import re
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from typing import Protocol

ITEM = "agent-hub-team"
PLATFORM = sys.platform
# an agent id as a file name: no separator, nothing hidden
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class SecretStore(Protocol):
    def get(self, agent_id: str) -> str | None: ...
    def set(self, agent_id: str, token: str) -> None: ...
    def delete(self, agent_id: str) -> None: ...


class KeychainStore:
    def __init__(self, item: str = ITEM, binary: str = "security"):
        self.item, self.bin = item, binary

    def get(self, agent_id: str) -> str | None:
        r = subprocess.run(
            [self.bin, "find-generic-password", "-s", self.item, "-a", agent_id, "-w"],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return r.stdout.strip() or None if r.returncode == 0 else None

    def set(self, agent_id: str, token: str) -> None:
        # `security -i` reads its commands from stdin, so the token is never in argv (visible to `ps`). Values are shlex-quoted for security's
        # own command parser; a token or id with a quote/newline is refused rather than escaped.
        for v in (agent_id, token):
            if not v or any(c in v for c in "\n\r\x00"):
                raise RuntimeError("keychain write refused: bad value")
        line = f"add-generic-password -U -s {shlex.quote(self.item)} -a {shlex.quote(agent_id)} -w {shlex.quote(token)}\n"
        r = subprocess.run([self.bin, "-i"], input=line, capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise RuntimeError(f"keychain write failed for {agent_id} (exit {r.returncode})")

    def delete(self, agent_id: str) -> None:
        """Remove the item; an item that is not there is fine (idempotent teardown)."""
        r = subprocess.run(
            [self.bin, "delete-generic-password", "-s", self.item, "-a", agent_id],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if r.returncode not in (0, 44):  # 44 = errSecItemNotFound
            raise RuntimeError(f"keychain delete failed for {agent_id} (exit {r.returncode})")


def on_mac() -> bool:
    return PLATFORM == "darwin"


def token_folder() -> Path:
    base = os.environ.get("TEAMS_STATE_DIR") or "~/.local/state/agent-teams"
    return Path(base).expanduser() / "tokens"


def _private(st: os.stat_result) -> bool:
    """This user's, and nobody else may read, write or enter it."""
    return st.st_uid == os.geteuid() and not st.st_mode & 0o077


def read_token_file(folder: Path, agent_id: str) -> str | None:
    """The token, or None: no file, or a file or folder that is not private (said on stderr, never what is in it)."""
    if not NAME.fullmatch(agent_id):
        return None
    path = folder / agent_id
    try:
        held = os.lstat(folder)
        if not (stat.S_ISDIR(held.st_mode) and _private(held)):
            print(f"token not read: {folder} is not a private folder of this user", file=sys.stderr)
            return None
        # a link or a pipe is no token file
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd) as f:
            st = os.fstat(fd)
            if not (stat.S_ISREG(st.st_mode) and _private(st)):
                print(f"token not read: {path} is not a private file of this user", file=sys.stderr)
                return None
            return f.read(4096).strip() or None
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        print(f"token not read: {path}: {type(e).__name__}", file=sys.stderr)
        return None


class FileStore:
    def __init__(self, folder: Path | None = None):
        self.folder = folder or token_folder()

    def get(self, agent_id: str) -> str | None:
        return read_token_file(self.folder, agent_id)

    def set(self, agent_id: str, token: str) -> None:
        if not NAME.fullmatch(agent_id) or not token or any(c in token for c in "\n\r\x00"):
            raise RuntimeError("token file write refused: bad value")
        new = self.folder / f".{agent_id}.{os.getpid()}.new"
        try:
            self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            held = os.lstat(self.folder)
            if not stat.S_ISDIR(held.st_mode) or held.st_uid != os.geteuid():
                raise RuntimeError(
                    f"token file write refused: {self.folder} is not a folder of this user"
                )
            os.chmod(self.folder, 0o700)
            new.unlink(missing_ok=True)
            fd = os.open(new, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w") as f:
                os.fchmod(fd, 0o600)
                f.write(token + "\n")
            os.replace(new, self.folder / agent_id)
        except OSError as e:
            with contextlib.suppress(OSError):
                new.unlink(missing_ok=True)
            raise RuntimeError(
                f"token file write failed for {agent_id} ({type(e).__name__})"
            ) from None

    def delete(self, agent_id: str) -> None:
        """Remove the file; one that is not there is fine (idempotent teardown)."""
        if not NAME.fullmatch(agent_id):
            raise RuntimeError("token file delete refused: bad agent id")
        try:
            (self.folder / agent_id).unlink(missing_ok=True)
        except OSError as e:
            raise RuntimeError(
                f"token file delete failed for {agent_id} ({type(e).__name__})"
            ) from None


def default_store() -> SecretStore:
    return KeychainStore() if on_mac() else FileStore()


def where(agent_id: str) -> str:
    """Where an agent's token is looked for on this host, for an error text."""
    if on_mac():
        return f"Keychain item {ITEM}, account {agent_id}"
    return f"token file {token_folder() / agent_id}"


def file_command(agent_id: str) -> str:
    """The shell that prints one agent's token from its file."""
    q = shlex.quote
    return f"{q(sys.executable)} -I {q(__file__)} {q(str(token_folder()))} {q(agent_id)}"


class FakeStore:
    def __init__(self) -> None:
        self.d: dict[str, str] = {}

    def get(self, agent_id: str) -> str | None:
        return self.d.get(agent_id)

    def set(self, agent_id: str, token: str) -> None:
        self.d[agent_id] = token

    def delete(self, agent_id: str) -> None:
        self.d.pop(agent_id, None)


def main(argv: list[str]) -> int:
    token = read_token_file(Path(argv[0]), argv[1]) if len(argv) == 2 else None
    if not token:
        return 1
    print(token)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
