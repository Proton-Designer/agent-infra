"""ONE-HUB: one hub works on a database at a time. `hub.serve` takes `<db>.owner` before the server starts, because uvicorn runs
the whole start-up (migrations, seed, presence reset, every loop) before it finds out that the port is taken. The lock is the
kernel's (flock), so it goes with the process however that ends; the file only says who has it. Only `hub.serve` takes it: the
CLI, tests and `create_app` work beside a running hub."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path

WAIT_S = 10.0  # a hub that is stopping needs about 3 s
POLL_S = 0.2


class Taken(Exception):
    def __init__(self, pid: int | None) -> None:
        super().__init__(f"another hub (pid {pid or '?'}) works on this database")
        self.pid = pid


def take(db_path: str, wait_s: float | None = None) -> int:
    """The open, locked file of this database; keep it open for as long as the hub runs. Raises Taken after `wait_s`."""
    path = Path(db_path).resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(
        path.with_name(path.name + ".owner"), os.O_RDWR | os.O_CREAT, 0o600
    )  # not inherited by programs it starts
    end = time.monotonic() + (WAIT_S if wait_s is None else wait_s)
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= end:
                who = None
                with contextlib.suppress(OSError, ValueError, TypeError, KeyError):
                    who = int(json.loads(os.pread(fd, 200, 0))["pid"])
                os.close(fd)
                raise Taken(who) from None
            time.sleep(POLL_S)
    os.ftruncate(fd, 0)
    os.pwrite(
        fd,
        json.dumps(
            {"pid": os.getpid(), "since": datetime.now(UTC).isoformat(timespec="seconds")}
        ).encode(),
        0,
    )
    return fd
