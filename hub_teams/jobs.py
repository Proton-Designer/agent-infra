#!/usr/bin/env python3
"""agent-job: heavy work on one host, in lanes, so no agent waits behind someone else's long job for nothing (TASK-214).

    agent-job test|build|deploy [--what TEXT] -- <command...>
    agent-job status [--json]

Lanes: `test` and `build` share ONE slot per host (niced; they also wait while macOS reports memory pressure); `deploy` has its own slot,
so a short deploy never queues behind a 15-minute test suite, and two deploys never overlap. Each slot is served first come, first
served. The slot is an flock, so a holder that dies frees it by itself; waiting tickets of dead processes are dropped.

Nesting (a job that calls agent-job, directly or through a script) never queues behind itself: the job's children carry
AGENT_JOBS_HELD, and a lane the same job tree already holds is entered at once. A test/build inside a deploy is refused: two
trees taking the two slots in opposite orders could wait for each other for ever.

State: $AGENT_JOBS_DIR (default ~/.local/state/agent-jobs), shared by every team on the host. Standard library only and valid for any
python3: the team launcher copies this file to `<home>/.agent-team/bin/agent-job`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

# the one wording of the rule, delivered by the team charter, the session-start brief and hub_channel
NEVER_BLOCK = (
    "NEVER BLOCK (hard): anything that can take more than 20 s (tests, builds, deploys, agent-job, waiting for something) runs in the "
    "background (Claude Code: run_in_background). Keep reading and answering messages; never sleep-poll; act on the completion notice."
)
USE_LANES = (
    "Run tests, builds and deploys through `agent-job test|build|deploy -- <command>` (on PATH, or `.agent-team/bin/agent-job`); "
    "`agent-job status` shows who is running what."
)
LANES = {"test": "heavy", "build": "heavy", "deploy": "deploy"}  # lane -> slot
HEAVY = "heavy"
HELD = "AGENT_JOBS_HELD"  # "slot=holderpid,..." of the lanes the surrounding job tree holds
POLL_S = 0.5
SAY_EVERY_S = 30.0
USAGE = (
    "usage: agent-job test|build|deploy [--what TEXT] -- <command...>  |  agent-job status [--json]"
)


def state_dir() -> Path:
    d = Path(os.environ.get("AGENT_JOBS_DIR") or "~/.local/state/agent-jobs").expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def memory_pressure() -> int:
    """macOS memory pressure level: 1 normal, 2 warn, 4 critical. 1 when it cannot be read (never hold on a guess)."""
    fake = os.environ.get("AGENT_JOBS_PRESSURE_FILE")  # tests: a file holding the level
    try:
        if fake:
            return int(Path(fake).read_text().strip() or 1)
        r = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return int(r.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _read(path: Path) -> dict:
    try:
        d = json.loads(path.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _queue(slot: str) -> list[Path]:
    """Live tickets, oldest first; those of dead processes are removed."""
    q = state_dir() / f"{slot}.queue"
    q.mkdir(exist_ok=True)
    out = []
    for p in sorted(q.iterdir()):
        pid = p.name.rpartition(".")[2]
        if pid.isdigit() and _alive(int(pid)):
            out.append(p)
        else:
            p.unlink(missing_ok=True)
    return out


def _try_lock(slot: str) -> int | None:
    fd = os.open(state_dir() / f"{slot}.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def holder(slot: str) -> dict:
    """Who has the slot right now ({} when free: a note left by a killed holder does not count, the lock does)."""
    fd = _try_lock(slot)
    if fd is not None:
        os.close(fd)
        return {}
    return _read(state_dir() / f"{slot}.holder") or {"who": "?", "what": "?"}


def _held() -> dict[str, int]:
    """The lanes a surrounding job of ours holds NOW. A value left in the environment of something that outlived its job names a
    pid that no longer holds the lane, so it counts for nothing."""
    out = {}
    for part in os.environ.get(HELD, "").split(","):
        slot, _, pid = part.partition("=")
        if slot in LANES.values() and pid.isdigit() and holder(slot).get("pid") == int(pid):
            out[slot] = int(pid)
    return out


def _label(entry: dict) -> str:
    since = int(time.time() - float(entry.get("since") or time.time()))
    return f"{entry.get('who', '?')}: {entry.get('what', '?')} ({since}s)"


def _say(text: str) -> None:
    print(f"agent-job: {text}", file=sys.stderr, flush=True)


def _wait_turn(slot: str, ticket: Path) -> int:
    """Block until this ticket is the oldest, the machine has room (heavy slot) and the lock is ours; returns the lock fd."""
    said, last = "", 0.0
    while True:
        queue = _queue(slot)
        why = ""
        if not queue or queue[0] != ticket:
            held = holder(slot)
            why = f"waiting: {len([p for p in queue if p < ticket])} ahead" + (
                f"; running now {_label(held)}" if held else ""
            )
        elif slot == HEAVY and (level := memory_pressure()) >= 2:
            why = f"holding: memory pressure is {'critical' if level >= 4 else 'warn'}"
        else:
            fd = _try_lock(slot)
            if fd is not None:
                return fd
            why = f"waiting: running now {_label(holder(slot))}"
        key = why.split(";")[0].split("(")[0]
        if key != said or time.monotonic() - last >= SAY_EVERY_S:
            said, last = key, time.monotonic()
            _say(why)
        time.sleep(POLL_S)


def run(lane: str, command: list[str], what: str = "") -> int:
    slot = LANES[lane]
    held = _held()
    if slot in held:  # nested in a job that has this lane: run in its process group, no queueing
        try:
            os.execvp(command[0], command)
        except OSError as e:
            _say(f"cannot start {command[0]}: {e.strerror}")
            return 127
    if slot == HEAVY and "deploy" in held:
        _say(
            f"refused: a {lane} job inside a deploy job can deadlock the lanes; run it before the deploy"
        )
        return 2
    entry = {
        "who": os.environ.get("AGENT_TEAM_AGENT") or os.environ.get("USER") or "?",
        "lane": lane,
        "what": " ".join((what or " ".join(command)).split())[:160],
        "where": os.path.basename(os.getcwd()),
        "since": time.time(),
        "pid": os.getpid(),
    }
    state_dir().joinpath(f"{slot}.queue").mkdir(exist_ok=True)
    ticket = state_dir() / f"{slot}.queue" / f"{time.time_ns():020d}.{os.getpid()}"
    ticket.write_text(json.dumps(entry))
    note = state_dir() / f"{slot}.holder"
    fd, child = None, None

    def forward(sig: int, _frame: object) -> None:
        if child is None:
            raise KeyboardInterrupt
        with contextlib.suppress(ProcessLookupError):
            os.killpg(
                child.pid, sig
            )  # the job's whole process group: nothing is left running behind a stopped job

    old = {s: signal.signal(s, forward) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        fd = _wait_turn(slot, ticket)
        ticket.unlink(missing_ok=True)
        entry["since"] = time.time()
        note.write_text(json.dumps(entry))
        argv = ["/usr/bin/nice", "-n", "10", *command] if slot == HEAVY else command
        try:
            held[slot] = os.getpid()
            env = {**os.environ, HELD: ",".join(f"{s}={p}" for s, p in held.items())}
            child = subprocess.Popen(argv, start_new_session=True, env=env)
        except OSError as e:
            _say(f"cannot start {command[0]}: {e.strerror}")
            return 127
        rc = child.wait()
        return 128 - rc if rc < 0 else rc
    except KeyboardInterrupt:
        return 130
    finally:
        ticket.unlink(missing_ok=True)
        if fd is not None:
            note.unlink(missing_ok=True)
            os.close(fd)
        for s, h in old.items():
            signal.signal(s, h)


def status() -> dict:
    out = {}
    for slot in sorted(set(LANES.values())):
        out[slot] = {"running": holder(slot) or None, "queued": [_read(p) for p in _queue(slot)]}
    out["memory_pressure"] = memory_pressure()
    return out


def main(argv: list[str]) -> int:
    if argv[:1] == ["status"]:
        s = status()
        if "--json" in argv:
            print(json.dumps(s))
            return 0
        for slot, name in ((HEAVY, "test/build"), ("deploy", "deploy")):
            running = s[slot]["running"]
            print(f"{name}: {_label(running) if running else 'free'}")
            for i, e in enumerate(s[slot]["queued"], 1):
                print(f"  {i}. waiting {_label(e)}")
        level = s["memory_pressure"]
        print(f"memory: {'critical' if level >= 4 else 'warn' if level >= 2 else 'normal'}")
        return 0
    if len(argv) >= 1 and argv[0] in LANES:
        lane, rest, what = argv[0], argv[1:], ""
        if rest[:1] == ["--what"] and len(rest) >= 2:
            what, rest = rest[1], rest[2:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if rest:
            return run(lane, rest, what)
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
