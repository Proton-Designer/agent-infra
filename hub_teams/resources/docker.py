"""RM-1c: the memory inside the Docker machine (Colima), which macOS cannot see. That machine has a fixed 2 GB and no swap, so it
can run out, and Linux kills a container, while the Mini says "normal". Read once a minute on a thread of its own, so the 10-second
readings never wait for it; only while the machine runs, and never starting it. Too little there makes the level "tight"."""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable

COLIMA = shutil.which("colima") or "/opt/homebrew/bin/colima"  # launchd's PATH has no Homebrew
TIMEOUT_S = 10
FRESH_S = 180  # an older reading says nothing about now
TIGHT_BYTES = 500 * 1024**2  # our full check's test database alone takes about this much
DANGER_BYTES = 200 * 1024**2

Run = Callable[[list[str]], str | None]


def _colima(args: list[str]) -> str | None:
    """What the command printed; None when it did not succeed."""
    env = os.environ | {"PATH": f"{os.path.dirname(COLIMA)}:{os.environ.get('PATH', os.defpath)}"}
    try:
        done = subprocess.run([COLIMA, *args], capture_output=True, text=True, errors="replace", timeout=TIMEOUT_S, check=False, env=env, stdin=subprocess.DEVNULL)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def read(run: Run = _colima) -> tuple[int, int] | None:
    """(bytes a new program in the machine can still get, bytes it has in all); None when it is stopped or does not say."""
    if run(["status"]) is None:  # not running: nothing is asked of it
        return None
    for line in (run(["ssh", "--", "free", "-b"]) or "").splitlines():
        cells = line.split()
        if len(cells) >= 7 and cells[0] == "Mem:":  # total used free shared buff/cache available
            try:
                total, free = int(cells[1]), int(cells[6])
            except ValueError:
                return None
            return (free, total) if 0 <= free <= total and total else None
    return None


def would(free: int) -> str | None:
    """How short it is. The level counts either as "tight" (judge.py)."""
    return "danger" if free < DANGER_BYTES else "tight" if free < TIGHT_BYTES else None


class Machine:
    """The last reading, taken off to the side."""

    def __init__(
        self,
        read: Callable[[], tuple[int, int] | None] = read,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.read, self.clock = read, clock
        self.got: tuple[float, int, int] | None = None
        self.thread: threading.Thread | None = None

    def look(self) -> None:
        """Start a reading, unless the last one is still under way."""
        if self.thread is None or not self.thread.is_alive():
            self.thread = threading.Thread(target=self._take, daemon=True)
            self.thread.start()

    def _take(self) -> None:
        asked = self.clock()
        got = self.read()
        self.got = None if got is None else (asked, *got)

    def now(self) -> tuple[int, int] | None:
        got = self.got
        return None if got is None or self.clock() - got[0] > FRESH_S else (got[1], got[2])
