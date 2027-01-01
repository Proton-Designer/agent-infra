"""Every process and launchd job the drill starts, written down at once with the process's start time, so that it (or the next
run, after a crash) can end exactly those: a number that was given to another program since is left alone."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

from hub_teams import jobs
from scripts.breakit import guard

GRACE_S = 5.0


def started_at(pid: int) -> float | None:
    info = jobs.proc_info(pid)
    return None if info is None else info[0]


def only_one(folder: Path) -> int:
    """One drill at a time: a second one would end the first one's jobs as "left behind". The lock goes with the process."""
    fd = os.open(folder / "lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise guard.Refused("another drill is running on this copy's folder") from None
    return fd


class Ledger:
    def __init__(self, path: Path, launchctl: Callable[[list[str]], int] | None = None) -> None:
        self.path = path
        self.launchctl = launchctl or (lambda args: subprocess.run(["/bin/launchctl", *args], capture_output=True, check=False).returncode)  # fmt: skip

    def detach(self, folder: Path) -> bool:
        if not os.path.ismount(folder):
            return False
        return subprocess.run(["/usr/bin/hdiutil", "detach", str(folder), "-force"], capture_output=True, timeout=60, check=False).returncode == 0  # fmt: skip

    def _add(self, row: dict[str, object]) -> None:
        with self.path.open("a") as f:
            f.write(json.dumps(row) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def process(self, pid: int, what: str) -> None:
        """A process the drill started itself, as the leader of its own group (`start_new_session=True`)."""
        if pid <= 1 or pid in (os.getpid(), os.getppid()):
            raise guard.Refused(f"pid {pid} is not one the drill started")
        at = started_at(pid)
        if at is not None:  # already gone: nothing to end later
            self._add({"pid": pid, "start": at, "what": what})

    def job(self, label: str) -> None:
        """Written before the job is loaded."""
        self._add({"label": guard.label(label), "what": "launchd job"})

    def mount(self, folder: Path) -> None:
        """A disk image attached inside the drill's own folder."""
        self._add({"mount": str(guard.inside(folder, self.path.parent)), "what": "disk image"})

    def rows(self) -> list[dict]:
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return []
        out = []
        for line in lines:
            with contextlib.suppress(ValueError):  # a line cut by a crash
                out.append(json.loads(line))
        return out

    def end_all(self, sleep: Callable[[float], None] = time.sleep) -> list[str]:
        """End what is written down and still the same process; the launchd jobs first, or they would start them again.
        Returns what was ended."""
        ended = []
        rows = self.rows()
        for row in rows:
            if name := row.get("label"):
                try:
                    target = f"gui/{os.getuid()}/{guard.label(name)}"
                except guard.Refused as why:  # never booted out, and the rest is still ended
                    ended.append(f"left alone: {why}")
                    continue
                if self.launchctl(["bootout", target]) == 0:
                    ended.append(str(name))
        ours = [r for r in rows if "pid" in r and started_at(r["pid"]) == r["start"]]
        for sig in (signal.SIGCONT, signal.SIGTERM):  # a frozen one cannot take its TERM
            for r in ours:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(r["pid"], sig)
        end = time.monotonic() + GRACE_S
        while time.monotonic() < end and any(started_at(r["pid"]) == r["start"] for r in ours):
            with contextlib.suppress(ChildProcessError):
                os.waitpid(-1, os.WNOHANG)
            sleep(0.1)
        for r in ours:
            if started_at(r["pid"]) == r["start"]:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.killpg(r["pid"], signal.SIGKILL)
            ended.append(f"{r['what']} ({r['pid']})")
        for row in rows:  # after the processes: nothing holds a file on it any more
            if folder := row.get("mount"):
                try:
                    ok = self.detach(guard.inside(folder, self.path.parent))
                except guard.Refused as why:
                    ended.append(f"left alone: {why}")
                    continue
                if ok:
                    ended.append(f"disk image at {folder}")
        self.path.unlink(missing_ok=True)
        return ended
