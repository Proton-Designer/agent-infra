"""DEPLOY-LOCK: one deploy at a time, and everybody can ask whether one is at work. bash cannot flock on macOS, so the deploy
runs as the child of this program, which holds `<data>/run/deploy.lock` for as long as the child runs. The lock is the kernel's:
it goes with this process however that ends, so a deploy that was killed never keeps the next one out.

  python3 -I -S ops/hold.py run <data> -- <command...>    the command's own exit code; 75 when another deploy holds the lock
  python3 -I -S ops/hold.py deploying <data> [--max-min N]  0 = a deploy is at work, 1 = none

Deploys of older code (a rollback runs it) only make the folder `<data>/deploy.lock`: such a folder counts while it is young.
This code makes the folder too, for those older readers, with the file `ours` in it: then the flock alone decides."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time

OLD_MIN = 60  # an old-style folder older than this is left over
WAIT_S = 2.0  # somebody who only asks holds a shared lock for a moment


def lock_file(data: str) -> str:
    return os.path.join(data, "run", "deploy.lock")


def held(data: str) -> bool:
    try:
        fd = os.open(lock_file(data), os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _age(path: str) -> float:
    try:
        return time.time() - os.stat(path).st_mtime
    except OSError:
        return 0.0


def deploying(data: str, max_min: int | None = None) -> bool:
    """`max_min`: also a held lock stops counting after that long (a hung deploy must not silence the watchdog for ever)."""
    if held(data):
        return max_min is None or _age(lock_file(data)) < max_min * 60
    old = os.path.join(data, "deploy.lock")
    if not os.path.exists(old) or os.path.exists(os.path.join(old, "ours")):
        return False
    return _age(old) < (OLD_MIN if max_min is None else max_min) * 60


def take(data: str) -> int | None:
    """The open, locked file; None when another deploy holds it."""
    os.makedirs(os.path.join(data, "run"), mode=0o700, exist_ok=True)
    fd = os.open(
        lock_file(data), os.O_RDWR | os.O_CREAT, 0o600
    )  # not inherited by what the deploy starts
    end = time.monotonic() + WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.monotonic() >= end:
                os.close(fd)
                return None
            time.sleep(0.1)
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps({"pid": os.getpid(), "since": int(time.time())}).encode(), 0)
    return fd


def run(data: str, command: list[str]) -> int:
    fd = take(data)
    if fd is None:
        who = ""
        with contextlib.suppress(OSError), open(lock_file(data)) as f:
            who = f.read(200)
        print(f"another deploy is running ({lock_file(data)} {who})", file=sys.stderr)
        return 75
    child: subprocess.Popen | None = None

    def pass_on(signum: int, _frame: object) -> None:
        if child is not None:
            with contextlib.suppress(OSError):
                child.send_signal(signum)

    for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        signal.signal(s, pass_on)
    child = subprocess.Popen(command, env={**os.environ, "AGENT_INFRA_HELD": str(os.getpid())})
    code = child.wait()
    return code if code >= 0 else 128 - code


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(prog="hold")
    p.add_argument("verb", choices=("run", "deploying"))
    p.add_argument("data")
    p.add_argument("--max-min", type=int, default=None)
    command = argv[argv.index("--") + 1 :] if "--" in argv else []
    a = p.parse_args(argv[: argv.index("--")] if "--" in argv else argv)
    if a.verb == "deploying":
        return 0 if deploying(a.data, a.max_min) else 1
    if not command:
        p.error("run needs `-- <command>`")
    return run(a.data, command)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
