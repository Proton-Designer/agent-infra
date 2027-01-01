"""SIGNIN-FROM-HUB: a hidden terminal for `claude auth login`. No window opens on this machine, what the command prints is kept
in memory only (never logged), and the process group is ended for sure: on request, when this program dies (the terminal hangs
up), and by a hard time limit the command carries with it."""

from __future__ import annotations

import contextlib
import fcntl
import os
import pty
import select
import signal
import struct
import subprocess
import sys
import termios
from pathlib import Path

HARD_LIMIT_S = 660  # a little over the 10 minutes an attempt has: only for a host that can no longer end it itself
KEEP = 16_000  # characters of output kept, the newest
END_WAIT_S = 3.0
# Its own session with this terminal as the controlling one (so a hang-up reaches it), an alarm that survives exec, then the command.
_RUNNER = (
    "import fcntl,os,signal,sys,termios\n"
    "os.setsid(); fcntl.ioctl(0, termios.TIOCSCTTY, 0); signal.alarm(int(sys.argv[1])); os.execvp(sys.argv[2], sys.argv[2:])"
)


def no_browser(base: Path) -> Path:
    """A folder with an `open` that opens nothing, to stand first on the command's PATH."""
    folder = base / "no-browser"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in ("open", "xdg-open"):
        stub = folder / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o700)
    return folder


class Terminal:
    def __init__(self, argv: list[str], env: dict[str, str], cwd: Path, limit_s: int = HARD_LIMIT_S):  # fmt: skip
        master, slave = pty.openpty()
        try:
            # very wide: a link that is wrapped cannot be read back
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 2000, 0, 0))
            self.proc = subprocess.Popen(
                [sys.executable, "-I", "-c", _RUNNER, str(limit_s), *argv],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                env=env,
                cwd=cwd,
            )
        except BaseException:
            os.close(master)
            raise
        finally:
            os.close(slave)
        self._fd: int | None = master
        self._raw = b""

    def read(self, wait_s: float = 0.0) -> str:
        """Everything kept so far, after taking in what has arrived."""
        while self._fd is not None and select.select([self._fd], [], [], wait_s)[0]:
            wait_s = 0.0
            try:
                got = os.read(self._fd, 4096)
            except OSError:
                break
            if not got:
                break
            self._raw = (self._raw + got)[-KEEP:]
        return self._raw.decode(errors="replace")

    def forget(self) -> None:
        self._raw = b""

    def send(self, data: str) -> None:
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.write(self._fd, data.encode())

    def code(self) -> int | None:
        """The exit status; None while it runs."""
        return self.proc.poll()

    def end(self) -> None:
        """TERM, then KILL, to the whole group; then the terminal is closed."""
        for sig in (signal.SIGTERM, signal.SIGKILL):
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, sig)
            if self.proc.poll() is None:
                with contextlib.suppress(ProcessLookupError):
                    self.proc.send_signal(sig)  # it may not have made its group yet
                with contextlib.suppress(subprocess.TimeoutExpired):
                    self.proc.wait(END_WAIT_S)
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None
        self._raw = b""
