"""Run a service command in its own process group and leave nothing of it behind.

`ops run <service>` execs this (`python -I -S ops/supervise.py cmd...`, standard library only, so it stays small). The services
are `uv run` chains: when launchd stopped a job whose service did not exit, it killed the top `uv` only and the inner uv and
uvicorn lived on with parent 1 (BRAIN-MCP-ORPHANS). On SIGTERM/SIGINT/SIGHUP, or when our parent dies, the whole group gets
SIGTERM, and SIGKILL after GRACE_S (below launchd's exit timeout of 5 s, as `launchctl print` shows it for these jobs, so we act
before launchd does).
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time

GRACE_S = 4.0
POLL_S = 0.1


def _signal_group(pgid: int, sig: int) -> bool:
    """False when the group has no process left that can be signalled."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):  # macOS: EPERM for a group of zombies only
        return False
    return True


def run(cmd: list[str], grace: float = GRACE_S) -> int:
    asked: list[int] = []
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda n, _f: asked.append(n))
    parent = os.getppid()
    child = subprocess.Popen(cmd, start_new_session=True)  # noqa: S603 (our own fixed argv)
    deadline: float | None = None

    def stop() -> float:
        _signal_group(child.pid, signal.SIGTERM)
        return time.monotonic() + grace

    while child.poll() is None:
        if deadline is None:
            if asked or os.getppid() != parent:
                deadline = stop()
        elif time.monotonic() >= deadline:
            _signal_group(child.pid, signal.SIGKILL)
        time.sleep(POLL_S)
    # the command exited: whatever it left in its group goes too
    if _signal_group(child.pid, 0):
        deadline = deadline or stop()
        while _signal_group(child.pid, 0):
            if time.monotonic() >= deadline:
                _signal_group(child.pid, signal.SIGKILL)
            time.sleep(POLL_S)
    rc = child.returncode
    if asked and rc == -signal.SIGTERM:
        return 0  # we asked it to stop and it did
    return rc if rc >= 0 else 128 - rc


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(run(sys.argv[1:]))
