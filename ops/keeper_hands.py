"""THE KEEPER's hands: the three steps that ops/keeper.py may ask for. Standard library only, and no syntax newer than Python 3.9.

- term: `launchctl kill SIGTERM`. launchd starts the job again when it has ended (KeepAlive). Never `kickstart -k`.
- kill: SIGKILL to the job's top process, everything below it, and what is left of the process groups that ops/supervise.py wrote down
  for this service. Each one is looked up with its start time and looked up again right before the signal; a number that by then
  belongs to somebody else gets none. Never by name or by port.
- load: `launchctl bootstrap` of the installed plist, when the job is still not loaded.

Each returns "" when it was done, else why not, in words."""

from __future__ import annotations

import os
import signal
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import supervise  # noqa: E402

LIMIT_S = 15


def _launchctl(*args: str) -> tuple:
    command = [os.environ.get("LAUNCHCTL") or "/bin/launchctl", *args]
    try:
        got = subprocess.run(command, capture_output=True, text=True, timeout=LIMIT_S)  # noqa: S603
    except (OSError, subprocess.SubprocessError) as e:
        return 1, type(e).__name__
    return got.returncode, " ".join((got.stderr or got.stdout).split())[:160]


def parents() -> dict:
    """{pid: parent}; {} when `ps` cannot say."""
    try:
        out = subprocess.run(  # noqa: S603
            ["/bin/ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=LIMIT_S
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    pairs = (line.split() for line in out.splitlines())
    return {
        int(p[0]): int(p[1]) for p in pairs if len(p) == 2 and p[0].isdigit() and p[1].isdigit()
    }


def below(top: int, up: dict) -> set:
    found = {top}
    while True:
        more = {pid for pid, parent in up.items() if parent in found} - found
        if not more:
            return found
        found |= more


def targets(pid: int, record: str) -> dict:
    """{pid: start time} of everything that is this service now."""
    table = supervise.processes()
    up = parents()
    if pid not in table or not up:
        return {}
    mine = below(pid, up) if pid > 1 else set()
    for group in supervise.left_over(supervise.read_record(record), table):
        mine.update(supervise.members(group, table))
    safe, p = {1}, os.getpid()  # the keeper itself and whoever started it
    while p and p not in safe:
        safe.add(p)
        p = up.get(p, 0)
    return {p: table[p][1] for p in mine - safe if p in table}


def term(label: str) -> str:
    code, why = _launchctl("kill", "SIGTERM", f"gui/{os.getuid()}/{label}")
    return "" if code == 0 else f"launchctl could not signal it ({why})"


def kill(pid: int, record: str) -> str:
    if pid <= 1:
        return "its process is not known"
    found = targets(pid, record)
    if not found:
        return "its process is gone, or the processes could not be listed"
    now = supervise.processes()
    hit = 0
    for p, start in found.items():
        if p in now and now[p][1] == start:
            try:
                os.kill(p, signal.SIGKILL)
                hit += 1
            except OSError:
                pass
    return "" if hit else "nothing was left to end"


def start(label: str) -> str:
    """A run of a periodic job now. Without `-k`: a run under way is left alone."""
    code, why = _launchctl("kickstart", f"gui/{os.getuid()}/{label}")
    return "" if code == 0 else f"launchctl could not start it ({why})"


def load(label: str, plist: str) -> str:
    target = f"gui/{os.getuid()}"
    if _launchctl("print", f"{target}/{label}")[0] == 0:
        return "it is loaded already"
    code, why = _launchctl("bootstrap", target, plist)
    return "" if code == 0 else f"launchctl could not load it ({why})"
