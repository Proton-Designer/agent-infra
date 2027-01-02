#!/usr/bin/env python3
"""agent-job: heavy work on one host, in lanes, so no agent waits behind someone else's long job for nothing (TASK-214).

    agent-job test|build|drill|deploy [--urgent] [--docker] [--card ID] [--what TEXT] -- <command...>
    agent-job test --short [...] -- <command...>   the lane for short jobs; a pytest run of 1 to 3 named files goes there by itself
    agent-job status [--json]
    agent-job ask [on|off]                   one message to the owner of an idle job, or of a load (off at first)
    agent-job stays ID TIME|--off            something left running that must stay until then
    agent-job release --card ID | --off      a team lead marks the card of the release being checked (teams without the turn)
    agent-job pass record | pass check <tree>
    agent-job away [off | practice MACHINE | on MACHINE]     may another computer take a test that waits here (off at first)

Lanes: `test` and `build` share a small pool of slots per host (niced). The first slot is always usable; extra ones
($AGENT_JOBS_TEST_SLOTS, default 2 in all) are given out only while at least $AGENT_JOBS_MIN_FREE_PCT (default 50) percent of memory is
free. `deploy` has its own slot, so a short deploy never queues behind a test suite, and two deploys never overlap. One queue per
lane, first come, first served, but a job that took 10 minutes or more the last time (or a `make check`) lets the shorter ones go
first until it has waited 20 minutes: replayed over a week of real jobs this cut the long waits of short jobs by 28 percent.

`drill` has one slot of its own, not one of the test slots: a fault drill runs for half an hour and mostly waits. It is niced and
held for memory and disk like a test. It is not started from inside a test, build or deploy job. It takes the PLACE of one test
(a second Neo4j beside two tests made macOS say "warn"): while it runs, one test slot fewer is given out, and a drill whose turn
it is holds that place, so the next test waits for it. Tests without end cannot keep it out: it starts when one of those running
ends (a hung one is stopped at its limit), and one test always goes on beside it.

`short` is a place beside the test slots for one short test job: `test --short`, or recognised by itself: pytest on one to three
named test files, no folder, no -n, no browser or Docker test, and not too long the last time. It also runs while memory is at
"warn" (never at critical, never under the disk floor) and beside a full check, for at most $AGENT_JOBS_SHORT_LIMIT_S (180) and
$AGENT_JOBS_SHORT_MB (700); past either it is ended, told "not short, run it normally", and the same work goes to the test slots
by itself the next time. While an urgent full check or release check waits in the test line, or any full check for 20 minutes, no
short job starts. A command that needs Docker is never short, whatever is asked.
`make handin` (alone, or as `bash -c "make handin > file 2>&1"`) is short but not small: 20 to 60 s and about 2.7 GB. It stands in the
test line like any test and keeps its place there; meanwhile it may take the place for short jobs, only while macOS says memory is
normal and as much is free as it used at most in its last runs, and only when no short job waits for that place.

An idle job: one that holds a test slot, uses under 2 percent of a core for 5 minutes while others wait, is said in `status` and in
door.jsonl. With `agent-job ask on` its owner also gets one hub message from a job that waits (sent with that job's own hub token),
and again at most an hour later. It asks; nothing is ever ended.

When memory has held the queue for 5 minutes, a waiting job picks the largest running test or drill that a member can end (a drill
counts with the services it started outside its own tree), asks its owner and tells both team leads in one line; with none, only
the leads hear what the largest load is. What a member left running for a day is asked about once a day, as a job starts;
`agent-job stays <id> +12h` keeps one. Both under the same switch: off, they only write "would ask X because Y" (door.jsonl).
Never Ayman or Jarvis, and nothing is ever ended.

Docker: its machine is small and what runs out of memory there is killed. A test, build or drill job that needs a large part of
it says `--docker`; a `make check` counts as one without the word. One such job at a time, in a line of its own, which it waits in
BEFORE the lane's queue, so that nothing else ever stands behind it: urgent first, then the release, then by arrival. One whose own
lane has no free slot stands behind one that could start now (the release's check does not), and gives the turn back for it; a later
job of its lane may then take the slot before it. Before its
turn starts the free memory in Docker's machine is read; with less than $AGENT_JOBS_DOCKER_NEED_MB it waits, naming the largest
containers, and after 10 minutes starts anyway. A reading that cannot be had holds nobody. Nothing in Docker is stopped.

Before the queue: a `make check` in a folder whose Makefile has a `static` target runs `make static` (format, lint, types) first, at once
and outside the lane. What fails there would have failed after the wait.

Memory: no heavy job starts while the OS reports pressure. A wait is written when it STARTS, with its reason: in the ticket (`status`
shows it; the supervisor reports the oldest to the hub) and in waits.jsonl (again each minute while it lasts). The peak memory of each
job is kept per lane. Each waiter holds a lock on its own ticket: a ticket whose lock is free belongs to nobody. A stopped waiter is
passed over until it runs again.

A job that runs longer than its lane's limit ($AGENT_JOBS_<LANE>_LIMIT_S) is stopped (exit 124): a hung job must not hold a slot for good. A slot is an flock, so a holder that dies frees it by
itself; waiting tickets of dead processes are dropped.

Disk: no test or build job starts while the temp folder's volume has less than $AGENT_JOBS_MIN_FREE_GB (default 12) GB free: a full
disk fails every run on the host. Deploys are not held; a disk that cannot be read holds nothing.

Urgent: `--urgent` (or AGENT_JOBS_URGENT=1) puts the job at the front of its lane's queue, behind only other urgent jobs; for a card the
owner marked urgent, or one the lead flags. A job already running is never stopped for it. An ordinary job that has waited
$AGENT_JOBS_AGE_S (1 h) counts as urgent, so a stream of urgent ones cannot starve it.

CPU: a heavy job is told how many worker processes it may run, in AGENT_JOBS_WORKERS: the core budget (AGENT_JOBS_CORE_BUDGET, default the
host's cores minus two) divided by the slots of the lane, so all concurrent test runs together stay inside it.

Green trees: `pass record` (in a clean checkout, after a full check passed) remembers the git tree hash of HEAD; `pass check <tree>` says
whether that exact tree already passed one, so the same tree is not tested again (ship uses it). Tests of a tree are only as good as the
tree is exact: a dirty checkout is never recorded.

The door (practice): each job's peak memory is also kept by KIND of command (the program and what says what it is: `pytest`,
`pytest files`, `make check`; never an argument's value), and at each start one line in door.jsonl says what a door that looked
at room would say, `run` or `wait`, and why: the largest of that kind's last 5 peaks plus $AGENT_JOBS_RESERVE_MB (3 GB, kept for
the owner's own apps and the voice assistant) against the memory that is free. A second line gives the job's real peak. Nothing
is held, refused or reordered by it.

The line by card (practice): a ticket says which version wrote it and where the job runs (repository, branch, commit; `--card`
names the card outright). The host's supervisor keeps `line.json` beside the queue: per open card whether Ayman or a lead marked
it urgent, whether others wait on it, and the branches bound to it. When a test or build job takes a slot, the order below is applied
to those waiting and the door's line says what it would have picked: urgent (Ayman's mark first, then the longest wait), then anything
that has waited 1 h, the release (the job runs on the commit its lead holds the turn to ship for, or was started with `--card` of the card the team's
lead marked with `agent-job release`: one per team, for 6 h or until the card is done), a card whose review verdict is still missing or that another card waits on,
the rest (short before long); equal ones take turns by team. No file, or one older than 15 minutes: every job is the rest. While
any ticket of an older version waits, the old order holds. Deploys keep their own slot and order. The old order still decides
every start.

Another computer (off at first; one setting, `agent-job away`): a test job that has waited $AGENT_JOBS_AWAY_AFTER_S (20 s) may be
offered to MACHINE, and KEEPS ITS PLACE HERE. Whatever comes first counts: green there ends the wait; its turn here starts it here
as ever, and the offer is taken back. So a computer that is off, asleep, slow or gone costs nobody a second, and a red there is never
believed: the job runs here. The place for short jobs comes first: a short job goes there, starts at once when it is free, and is
offered like any other only when it waits there. Only what has no effect outside its checkout may go: pytest on named test files of a clean checkout
whose commit the remote has, no full check, release, Docker, browser, serial or macOS test (`away_args`, `_may_go`). This file only
writes the offer into $STATE/away and reads the answer; the host's supervisor carries both (hub_teams/away.py). `practice`:
nothing is offered, door.jsonl says what would be and why not. AGENT_JOBS_HERE=1 keeps one job here.

Nesting (a job that calls agent-job, directly or through a script) never queues behind itself: the job's children carry
AGENT_JOBS_HELD, and a lane the same job tree already holds is entered at once. A test/build inside a deploy is refused: two
trees taking the two slots in opposite orders could wait for each other for ever.

State: $AGENT_JOBS_DIR (default ~/.local/state/agent-jobs), shared by every team on the host. Standard library only and valid for any
python3: the team launcher copies this file to `<home>/.agent-team/bin/agent-job`.
"""

from __future__ import annotations

import contextlib
import ctypes
import fcntl
import functools
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path
from string import Template

# the one wording of the rule, delivered by the team charter, the session-start brief and hub_channel
NEVER_BLOCK = (
    "NEVER BLOCK (hard): anything that can take more than 20 s (tests, builds, deploys, agent-job, waiting for something) runs in the "
    "background (Claude Code: run_in_background). Keep reading and answering messages; never sleep-poll; act on the completion notice."
)
USE_LANES = (
    "Run tests, builds and deploys through `agent-job test|build|deploy -- <command>` (on PATH, or `.agent-team/bin/agent-job`); "
    "`agent-job status` shows who is running what, your place in the queue and a rough wait."
)
LANES = {"test": "heavy", "build": "heavy", "drill": "drill", "deploy": "deploy"}  # lane -> slot
HEAVY, DRILL = "heavy", "drill"
SHORT = "short"  # its own slot and line; its jobs are of the lane `test`
SHORT_MB, SHORT_FILES = 700, 3
SHORT_TOLD = "not short, run it normally (`agent-job test -- ...`)"
HANDIN, HANDIN_MB = "handin", 2700  # its peak, until runs of it are on record
POOLS = sorted({*LANES.values(), SHORT})
NICED = (
    HEAVY,
    DRILL,
    SHORT,
)  # these yield the CPU, wait for memory and disk, and leave nothing running in their process group
DRILL_NEXT = (
    "next-drill"  # the lock of the drill whose turn it is, until a test has made room for it
)
DOCKER = "docker"  # the Docker turn: a lock and a line of its own, beside the lanes' slots
DOCKER_NEED_MB = 700  # what a full check takes in Docker's machine at its peak, and a little (measured, docs/runbooks)
DOCKER_WAIT_S, DOCKER_LOOK_S = 600, 15  # wait this long for room at most; look this often
DOCKER_TIMEOUT_S = 10
HELD = "AGENT_JOBS_HELD"  # "slot=holderpid,..." of the lanes the surrounding job tree holds
# a caller that hides its session from the command (foundry's ship) names it here for the result record; the job never sees it
RESULT_SESSION = "AGENT_JOBS_SESSION"
SESSION = "CLAUDE_CODE_SESSION_ID"  # set by Claude Code in what its session runs
URGENT = "AGENT_JOBS_URGENT"
WORKERS = "AGENT_JOBS_WORKERS"  # worker processes this heavy job may use (pytest -n)
POLL_S = 0.5
SAY_EVERY_S = 30.0
AGE_S = 3600  # an ordinary job waiting this long counts as urgent
LONG_S, LONG_AGE_S = 600, 1200  # a long job; how long it lets shorter ones go first
ORDER = 2  # of the queue; an older copy of this tool writes none
# of the ticket. A copy that lets the order by card DECIDE must raise it and apply that order only while every waiting ticket
# has the raised number: a copy of this one still orders the old way, and two orders in one queue can stop it for good
VERSION = 3
LINE_FILE, LINE_STALE_S = "line.json", 900  # written by the host's supervisor
MARK_FILE, MARK_S = (
    "line-release.json",
    6 * 3600,
)  # {team: the card its lead marked as the release, and when}
CARD_ID = re.compile(r"[0-9A-HJKMNP-TV-Z]{26}")
CARD_OF_COMMIT = re.compile(rf"\(card: ({CARD_ID.pattern})\)")  # as a commit message names its card
_ASSIGN = re.compile(r"[A-Za-z_]\w*=")
LIMIT_S = {
    SHORT: 180,
    HANDIN: 600,  # in the place for short jobs; 35 recorded runs took 55 s at most
    "test": 7200,
    "build": 7200,
    "drill": 7200,
    "deploy": 3600,
}  # the longest a job may run
KILL_GRACE_S = 10.0
TIMED_OUT = 124
WAIT_NOTE_EVERY_S = 60.0  # how often a wait that goes on is written to waits.jsonl again
PEAK_EVERY_S = 5.0
PEAK_EARLY_S = 30.0  # for this long it is looked at every second: a short job would otherwise be seen only while starting
KIND_PEAKS, KINDS_KEPT = 5, 300  # the door's memory: this many peaks for this many kinds
DOOR_BYTES = 2_000_000  # door.jsonl is moved aside past this; one older file is kept
# a job that holds a test slot while others wait and does nothing: under this share of one core, for this long
IDLE_CPU_PCT, IDLE_AFTER_S, IDLE_LOOK_S = 2, 300.0, 15.0
ASK_FILE, ASK_AGAIN_S, ASK_TIMEOUT_S = (
    "ask-idle.on",
    3600,
    5.0,
)  # the switch (a file); one message per idle job per hour
# MEMORY-ASK: memory has held the queue this long before anybody is asked; one such message an hour, under the switch of ASK_FILE
MEMORY_HOLD_S, MEMORY_HELD = 300, "holding: memory pressure"
MEMORY_ASKED, STAYS_FILE = "memory.asked", "stays.json"
WORTH_STOPPING_MB = 100  # a job that holds less would not free the queue
LEADS = "lead,agent-hub-2-lead-1"  # the two Agent Hub leads; $RESOURCES_SWITCH_APPROVERS, as in resources/control.py
LEFT_AGE_S, LEFT_AGAIN_S = (
    86400,
    86400,
)  # what a member left running, older than this: its owner is asked once a day
# AWAY: the other computer. The setting, how long a job waits first, how often it looks, when a silent offer is void
AWAY_FILE, AWAY_DIR, AWAY_HERE = "away.json", "away", "AGENT_JOBS_HERE"
AWAY_AFTER_S, AWAY_LOOK_S, AWAY_TOUCH_S, AWAY_STALE_S = 20, 1.0, 5.0, 30.0
MACHINE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
clock = time.time  # tests put a virtual clock here
USAGE = "usage: agent-job test|build|drill|deploy [--urgent] [--docker] [--card ID] [--what TEXT] -- <command...>  |  agent-job test --short -- <command...>  |  agent-job status [--json]  |  agent-job ask [on|off]  |  agent-job stays ID TIME|--off  |  agent-job pass record|check <tree>  |  agent-job release --card ID|--off  |  agent-job away [off|practice MACHINE|on MACHINE]"


def state_dir() -> Path:
    d = Path(os.environ.get("AGENT_JOBS_DIR") or "~/.local/state/agent-jobs").expanduser()
    d.mkdir(parents=True, exist_ok=True)
    return d


def linux_pressure(psi: Path, meminfo: Path) -> int | None:
    """The macOS scale from Linux: stall time (PSI, avg10) when the kernel has it, else MemAvailable. None: not Linux."""
    try:
        if psi.exists():
            avg = {
                f[0]: float(f[1].split("=")[1])
                for f in (x.split() for x in psi.read_text().splitlines())
                if len(f) > 1
            }
            return 4 if avg.get("full", 0) >= 10 else 2 if avg.get("some", 0) >= 10 else 1
        if meminfo.exists():
            pct = _meminfo_free_pct(meminfo)
            return 4 if pct < 10 else 2 if pct < 20 else 1
    except (OSError, ValueError, KeyError, IndexError, ZeroDivisionError):
        return 1
    return None


def _meminfo_free_pct(meminfo: Path) -> int:
    kb = {
        k: int(v.split()[0])
        for k, _, v in (x.partition(":") for x in meminfo.read_text().splitlines())
        if v.split()
    }
    return kb["MemAvailable"] * 100 // kb["MemTotal"]


def memory_pressure() -> int:
    """Memory pressure level: 1 normal, 2 warn, 4 critical. 1 when it cannot be read (never hold on a guess)."""
    fake = os.environ.get("AGENT_JOBS_PRESSURE_FILE")  # tests: a file holding the level
    try:
        if fake:
            return int(Path(fake).read_text().strip() or 1)
        level = linux_pressure(Path("/proc/pressure/memory"), Path("/proc/meminfo"))
        if level is not None:
            return level
        r = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return int(r.stdout.strip())
    except (OSError, ValueError, subprocess.SubprocessError):
        return 1


MIN_FREE_GB = 12  # 11 GB went in 15 minutes on 31 Dec 2026. At 15 the leads are told what may go (supervisor.BUILD_ROOM_GB)


def free_disk_gb() -> float | None:
    """GB (10^9 bytes) free where test runs write their temp files; None when it cannot be read (never hold on a guess)."""
    fake = os.environ.get("AGENT_JOBS_DISK_FILE")  # tests: a file holding the GB free
    try:
        if fake:
            return float(Path(fake).read_text().strip())
        return shutil.disk_usage(tempfile.gettempdir()).free / 1e9
    except (OSError, ValueError):
        return None


def low_disk() -> str:
    """Why the disk holds heavy jobs, or "" when it does not."""
    floor = _setting("AGENT_JOBS_MIN_FREE_GB", MIN_FREE_GB, 0, 1000)
    free = free_disk_gb()
    if free is None or free >= floor:
        return ""
    return f"holding: disk is low ({free:.1f} GB free, floor {floor} GB)"


def free_memory_pct() -> int:
    """Percent of memory free; 0 when it cannot be read (never open an extra slot on a guess)."""
    fake = os.environ.get("AGENT_JOBS_FREE_FILE")  # tests: a file holding the percentage
    try:
        if fake:
            return int(Path(fake).read_text().strip() or 0)
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            return _meminfo_free_pct(meminfo)
        r = subprocess.run(
            ["/usr/bin/memory_pressure", "-Q"], capture_output=True, text=True, timeout=10
        )
        return int(r.stdout.rsplit("free percentage:", 1)[1].strip().rstrip("%"))
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        ZeroDivisionError,
        subprocess.SubprocessError,
    ):
        return 0


def _setting(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.environ.get(name) or default)))
    except ValueError:
        return default


def slot_names(pool: str) -> list[str]:
    """The lock names of a lane. The first test slot keeps the old name, so an older copy of this tool shares it."""
    if pool != HEAVY:
        return [pool]
    return [
        HEAVY,
        *(f"{HEAVY}-{i}" for i in range(2, _setting("AGENT_JOBS_TEST_SLOTS", 2, 1, 8) + 1)),
    ]


def cap_env(workers: int, env: dict[str, str]) -> dict[str, str]:
    """`env` with every common runner told to stay within `workers` processes (the job's share of the core budget). A value the caller
    already set is kept (an explicit choice). vitest: VITEST_MAX_WORKERS / VITEST_MIN_WORKERS (v2+, vitest.dev/config/#maxworkers) and
    VITEST_MAX_THREADS / VITEST_MIN_THREADS (v0.x-1.x); pytest-xdist: PYTEST_XDIST_AUTO_NUM_WORKERS (`-n auto`, pytest-xdist docs);
    GNU make: MAKEFLAGS=-jN; cargo: CARGO_BUILD_JOBS (cargo config reference); Go: GOMAXPROCS (runtime package); uv:
    UV_CONCURRENT_BUILDS / UV_CONCURRENT_INSTALLS (uv environment reference). Jest has no worker env var (only --maxWorkers: it can read
    AGENT_JOBS_WORKERS), and NODE_OPTIONS is left alone."""
    n = str(workers)
    want = {
        "VITEST_MAX_WORKERS": n,
        "VITEST_MIN_WORKERS": "1",
        "VITEST_MAX_THREADS": n,
        "VITEST_MIN_THREADS": "1",
        "PYTEST_XDIST_AUTO_NUM_WORKERS": n,
        "MAKEFLAGS": f"-j{n}",
        "CARGO_BUILD_JOBS": n,
        "GOMAXPROCS": n,
        "UV_CONCURRENT_BUILDS": n,
        "UV_CONCURRENT_INSTALLS": n,
    }
    return {**want, **env}


def job_cpu(pids: list[int]) -> dict[int, int]:
    """pid -> CPU in percent of one core for the process and everything below it (one `ps`); {} when ps fails."""
    try:
        r = subprocess.run(
            ["ps", "-axo", "pid=,ppid=,pcpu="], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    kids: dict[int, list[int]] = {}
    cpu: dict[int, float] = {}
    for line in r.stdout.splitlines():
        f = line.split()
        try:
            pid, ppid, c = int(f[0]), int(f[1]), float(f[2])
        except (ValueError, IndexError):
            continue
        cpu[pid] = c
        kids.setdefault(ppid, []).append(pid)
    out = {}
    for root in pids:
        total, todo, seen = 0.0, [root], set()
        while todo:
            q = todo.pop()
            if q in seen:
                continue
            seen.add(q)
            total += cpu.get(q, 0.0)
            todo.extend(kids.get(q, []))
        out[root] = round(total)
    return out


def workers_per_job(pool: str = HEAVY) -> int:
    """Worker processes one heavy job may run: the core budget shared out over the lane's slots (never below 1)."""
    budget = _setting("AGENT_JOBS_CORE_BUDGET", max(1, (os.cpu_count() or 12) - 2), 1, 1024)
    return max(1, budget // len(slot_names(pool)))


def _all_names(pool: str) -> list[str]:
    """Every slot that is configured or has been used (another job may run with more slots than this shell's setting)."""
    used = [p.stem for p in state_dir().glob(f"{pool}-*.lock")]
    return list(dict.fromkeys([*slot_names(pool), *sorted(used)]))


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


@functools.lru_cache(maxsize=1)
def _libproc() -> ctypes.CDLL:
    return ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)


def proc_info(pid: int) -> tuple[float, bool] | None:
    """(when the process started in epoch seconds, whether it is stopped); None when it cannot be read."""
    try:
        stat = Path(f"/proc/{pid}/stat")
        if stat.exists():
            f = stat.read_text().rpartition(")")[2].split()
            btime = next(
                x for x in Path("/proc/stat").read_text().splitlines() if x.startswith("btime ")
            )
            return int(btime.split()[1]) + int(f[19]) / os.sysconf("SC_CLK_TCK"), f[0] in ("T", "t")
        buf = ctypes.create_string_buffer(
            136
        )  # struct proc_bsdinfo: pbi_status at 4, pbi_start_tvsec at 120
        if _libproc().proc_pidinfo(pid, 3, ctypes.c_uint64(0), buf, len(buf)) != len(buf):
            return None
        sec, usec = (ctypes.c_uint64 * 2).from_buffer(buf, 120)
        return sec + usec / 1e6, ctypes.c_uint32.from_buffer(buf, 4).value == 4  # SSTOP
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        return None


def _stamp(ticket: Path) -> float:
    """When the ticket was made, from its name."""
    try:
        return int(ticket.name.split(".")[-2]) / 1e9
    except (ValueError, IndexError):
        return 0.0


def _locked(path: Path) -> bool:
    """Whether a process holds its lock on this file (the OS frees it when the process dies, and at a reboot)."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _ticket_live(ticket: Path) -> bool:
    """A locked ticket is its waiter's. An unlocked one is stale, unless an older copy of this tool wrote it (no "lock" in it):
    then its process must be alive and older than the ticket (not another one that got the number later). Our own counts."""
    pid = ticket.name.rpartition(".")[2]
    if not pid.isdigit():
        return False
    if _locked(ticket):
        return True
    if _read(ticket).get("lock") or not _alive(int(pid)):
        return False
    info = proc_info(int(pid))
    return int(pid) == os.getpid() or info is None or info[0] <= _stamp(ticket) + 2


def _stopped(ticket: Path) -> bool:
    pid = ticket.name.rpartition(".")[2]
    info = proc_info(int(pid)) if pid.isdigit() else None
    return info is not None and info[1]


def _rank(ticket: Path, long: bool = False) -> tuple[int, float, str]:
    """Urgent ones (and ordinary ones that have waited AGE_S) first, then the short, then the long, each group by arrival; a stopped
    waiter after them all."""
    urgent, waited = ticket.name.count(".") == 2, clock() - _stamp(ticket)
    aged = waited >= (LONG_AGE_S if long else _setting("AGENT_JOBS_AGE_S", AGE_S, 60, 10**6))
    group = 3 if _stopped(ticket) else 0 if urgent or aged else 2 if long else 1
    return (group, _stamp(ticket), ticket.name)


def _script(command: list[str]) -> str:
    """What a shell was given to run on the line (`bash -c "..."`, `sh -lc "..."`); "" for any other command."""
    words = list(command)
    while words and (os.path.basename(words[0]) == "env" or _ASSIGN.match(words[0])):
        words = words[1:]
    if len(words) < 3 or os.path.basename(words[0]) not in ("sh", "bash", "zsh"):
        return ""
    return words[2] if re.fullmatch(r"-[a-z]*c[a-z]*", words[1]) else ""


def _segments(script: str) -> Iterator[list[str]]:
    """The commands of a shell script one by one, as words. A rough read: it ends quietly at what it cannot split."""
    lex = shlex.shlex(
        script.replace("\\\n", " ").replace("\n", " ; "), posix=True, punctuation_chars=";&|()"
    )
    lex.wordchars += "$:{}@+,%<>!^[]"
    words: list[str] = []
    with contextlib.suppress(ValueError):  # a quote that does not close
        while (word := lex.get_token()) is not None:
            if word and set(word) <= set(";&|()"):
                if words:
                    yield words
                words = []
            else:
                words.append(word)
        if words:
            yield words


def _cd_target(command: list[str]) -> str:
    """Where a script given to a shell goes before it does anything (`bash -c "cd X && ..."`), if X is a folder; else ""."""
    known = {"HOME": os.path.expanduser("~")}
    for words in _segments(_script(command)):
        if words[0] == "cd" and len(words) > 1:
            folder = os.path.expanduser(Template(words[1]).safe_substitute(known))
            return folder if "$" not in folder and os.path.isdir(folder) else ""
        if all(_ASSIGN.match(w) for w in words):  # `W=/path; cd $W && ...`
            known.update(
                (w.split("=", 1)[0], Template(w.split("=", 1)[1]).safe_substitute(known))
                for w in words
            )
        elif words[0] not in ("set", "export"):
            break
    return ""


def _run_folder(command: list[str]) -> str:
    """The folder the job works in: `uv run --directory D`, `make -C D` and a shell script's first `cd D` say it, else this
    process's own."""
    words = [os.path.basename(w) if i == 0 else w for i, w in enumerate(command)]
    flag = {"uv": "--directory", "make": "-C", "git": "-C"}.get(words[0] if words else "")
    if flag and flag in words[1:-1]:
        return words[words.index(flag, 1) + 1]
    return _cd_target(command) or "."


def _commit_card(folder: str) -> str:
    """The card of the newest commit here that the default branch does not have, as its `(card: <id>)` says; "" when none."""
    for base in ("main", "master"):
        try:
            done = subprocess.run(
                ["git", "-C", folder, "log", "--first-parent", "--format=%B", "--max-count=50", f"refs/heads/{base}..HEAD", "--"],
                capture_output=True, text=True, errors="replace", timeout=5,
            )  # fmt: skip
        except (OSError, subprocess.SubprocessError):
            break
        if not done.returncode:
            found = CARD_OF_COMMIT.search(done.stdout)
            return found[1] if found else ""
    return ""


def _where(command: list[str]) -> dict[str, str]:
    """The repository, branch and commit the job runs on, named as the hub's commit hook names them; {} outside a checkout."""
    try:
        done = subprocess.run(
            ["git", "-C", _run_folder(command), "rev-parse", "--path-format=absolute", "--git-common-dir", "HEAD",
             "--abbrev-ref", "HEAD"],
            capture_output=True, text=True, timeout=5,
        )  # fmt: skip
        common, sha, branch = done.stdout.split("\n")[:3]
    except (OSError, subprocess.SubprocessError, ValueError):
        return {}
    if done.returncode:
        return {}
    repo = os.path.dirname(common) if os.path.basename(common) == ".git" else common
    turn = hashlib.sha256(os.path.realpath(common).encode()).hexdigest()[
        :12
    ]  # foundry/ship/turn.py's name for it
    found = {"repo": os.path.realpath(repo), "branch": branch, "sha": sha, "turn": turn}
    if card := _commit_card(_run_folder(command)):
        found["commit_card"] = card
    return found


def _is_full_check(command: list[str]) -> bool:
    return bool(command) and Path(command[0]).name == "make" and "check" in command[1:]


def _steps(script: str) -> list[str]:
    """The parts of a script that take the time (make targets, pytest files and folders), so that the same work in another
    wrapping has the same length on record; [] when it has none of them."""
    steps = set()
    for words in _segments(script):
        while words and (
            _ASSIGN.match(words[0]) or words[0] in ("{", "}", "!", "time", "env", "nice")
        ):
            words = words[1:]
        if words[:2] == ["uv", "run"]:
            words = words[2:]
            while words and words[0].startswith("-"):
                words = words[2:] if words[0] in _UV_VALUE else words[1:]
        if words[:1] and words[0].startswith("python") and words[1:2] == ["-m"]:
            words = words[2:]
        if not words:
            continue
        program, rest = os.path.basename(words[0]), words[1:]
        if program == "make":
            steps.update(f"make {w}" for w in rest if re.fullmatch(r"[A-Za-z][\w-]*", w))
        elif program == "pytest":
            named = sorted(w.rstrip("/") for w in rest if w.startswith("tests") or ".py" in w)
            steps.add(" ".join(["pytest", *named]))
    return sorted(steps)


def _length_key(command: list[str], repo: str = "") -> str:
    steps = _steps(_script(command))
    text = "\n".join([repo, *steps]) if steps else shlex.join(command)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _lengths() -> dict[str, float]:
    got = _read(state_dir() / "lengths.json")
    return {k: v for k, v in got.items() if isinstance(v, (int, float))}


def _is_long(command: list[str], repo: str = "") -> bool:
    return _is_full_check(command) or _lengths().get(_length_key(command, repo), 0) >= LONG_S


_TEST_RUNNER = re.compile(r"pytest|python[\d.]*")
_AROUND = (
    "cd",
    "echo",
    "true",
    "tail",
    "head",
    "export",
    "set",
)  # what a script may do around its one pytest run
_BIG_TEST = re.compile(r"browser_page|\bfind_browser\b|testcontainers|docker_env")

_CONTAINERS = re.compile(r"^\s*(?:from|import)\s+testcontainers", re.M)
_FROM_TESTS = re.compile(
    r"^[ \t]*(?:from[ \t]+(tests(?:\.\w+)*|\.\w*)[ \t]+import[ \t]+(\([^)]*\)|[^\n#]*)|import[ \t]+(tests(?:\.\w+)+))", re.M
)  # fmt: skip


def _imported_tests(path: Path, text: str) -> set[Path]:
    """The files of the tests this one imports from: a fixture that starts a database is often another file's."""
    out = set()
    for module, names, whole in _FROM_TESTS.findall(text):
        module = module or whole
        parts = [x for x in module.split(".") if x]
        roots = [path.parent] if module.startswith(".") else [*path.parents]
        for root in roots:
            base = root.joinpath(*parts)
            if base.with_suffix(".py").is_file() and parts:
                out.add(base.with_suffix(".py"))
            elif base.is_dir() and (parts or module.startswith(".")):
                out |= {f for n in re.findall(r"\w+", names) if (f := base / f"{n}.py").is_file()}
            else:
                continue
            break
    return out


def _big_test(path: Path) -> bool:
    """A browser or a container, started by this file or by one it imports from; and what calls itself live."""
    text = path.read_text(errors="replace")
    return any(
        f.name.endswith("_live.py") or _BIG_TEST.search(f.read_text(errors="replace"))
        for f in (path, *_imported_tests(path, text))
    )


def _pytest_args(words: list[str]) -> list[str] | None:
    """What pytest is given on this line; None when the line is no pytest run."""
    while words and (_ASSIGN.match(words[0]) or os.path.basename(words[0]) in ("env", "time")):
        words = words[1:]
    if [os.path.basename(w) for w in words[:2]] == ["uv", "run"]:
        words = words[2:]
        while words and words[0].startswith("-"):
            words = words[2:] if words[0] in _UV_VALUE else words[1:]
    if not words or not _TEST_RUNNER.fullmatch(os.path.basename(words[0])):
        return None
    if os.path.basename(words[0]).startswith("python"):
        return words[3:] if words[1:3] == ["-m", "pytest"] else None
    return words[1:]


def _is_short(command: list[str], repo: str = "") -> bool:
    """One to three named test files and nothing that makes such a run big. When unsure: no."""
    script = _script(command)
    folder = Path(_cd_target(command) or ".")
    found: set[Path] = set()
    for words in _segments(script) if script else [list(command)]:
        args = _pytest_args(words)
        if args is None:
            # `X=...` alone, and the "1" that `2>&1` leaves behind when it is split
            if script and (words[0] in _AROUND or words[0].isdigit() or all(map(_ASSIGN.match, words))):  # fmt: skip
                continue
            return False
        here = 0
        for a in args:
            name = a.split("::", 1)[0]
            if a.startswith(("-n", "--numprocesses", "--dist")):
                return False
            if a.startswith("-"):
                continue
            path = folder / name
            if name.endswith(".py"):
                if not path.is_file():
                    return False
                found.add(path)
                here += 1
            elif path.is_dir():
                return False
        if not here:  # the whole suite
            return False
    if not 0 < len(found) <= SHORT_FILES:
        return False
    try:
        if any(map(_big_test, found)):
            return False
        # a container a conftest.py can start is not named in the test itself: then it must be said with --short
        above = {c for f in found for p in f.parents if (c := p / "conftest.py").is_file()}
        if any(_CONTAINERS.search(c.read_text(errors="replace")) for c in above):
            return False
    except OSError:
        return False
    return _lengths().get(_length_key(command, repo), 0) < 0.8 * LIMIT_S[SHORT]


def _is_handin(command: list[str]) -> bool:
    """`make handin` and no other work beside it. Settings given on the line (WORKERS=12) could make it bigger: then no."""
    script, made = _script(command), False
    for words in _segments(script) if script else [list(command)]:
        plain: list[str] = []
        skip = False
        for w in words if script else []:  # where a script sends its output is no work
            if skip or (sent := re.match(r"\d*[<>]+", w)):
                skip = not skip and bool(sent) and sent.end() == len(w)
                continue
            plain.append(w)
        words = plain if script else words
        if script and (not words or words[0].isdigit() or words[0] in _AROUND):
            if "WORKERS" in " ".join(words):
                return False
            continue
        rest = words[1:] if os.path.basename(words[0]) == "make" else []
        if (rest[2:] if rest[:1] == ["-C"] else rest) != ["handin"] or made:
            return False
        made = True
    return made


def _handin_beside() -> int | None:
    """The lock of the place for short jobs for a hand-in check that waits in the test line, or None: it goes on waiting there."""
    if memory_pressure() != 1 or low_disk() or _queue(SHORT) or _check_goes_first():
        return None
    need = max(_kind_peaks().get("make handin") or [HANDIN_MB])
    if _total_mb() * free_memory_pct() // 100 < need:
        return None
    return _try_lock(SHORT)


def _check_goes_first() -> bool:
    """A full check stands in the test line that the memory of one short job after another could hold there: an urgent one or the
    release's at once, any other after LONG_AGE_S. `long`: an older copy of this tool writes no `check`."""
    line = _line_file()
    for e in map(_read, _queue(HEAVY)):
        check = e.get("check") or e.get("long") or _released(e) or _marked(e, line)
        if e.get("urgent") and check:
            return True
        if e.get("check") and clock() - float(e.get("since") or clock()) >= LONG_AGE_S:
            return True
    return False


def _remember_length(command: list[str], seconds: float, repo: str = "") -> None:
    """How long this work took last, for its place in the queue next time: this very command, or for a script its steps in that
    repository. Only a digest is kept."""
    with contextlib.suppress(OSError):
        path = state_dir() / "lengths.json"
        key = _length_key(command, repo)
        kept = [*((k, v) for k, v in _lengths().items() if k != key)][-300:]
        tmp = path.with_suffix(f".{os.getpid()}")
        tmp.write_text(json.dumps(dict([*kept, (key, round(seconds))])))
        tmp.replace(path)


def _queue(slot: str) -> list[Path]:
    """Live tickets, the next one first; stale ones are removed."""
    q = state_dir() / f"{slot}.queue"
    q.mkdir(exist_ok=True)
    out = []
    for p in q.iterdir():
        if _ticket_live(p):
            out.append(p)
        else:
            p.unlink(missing_ok=True)
    # An older copy of this tool orders by file name. While one of them waits, so does this one: two orders in one queue can each
    # name the other's ticket as next, and then nobody starts. No ageing and no passing over until it has had its turn.
    seen = {p: _read(p) for p in out}
    if any(not e.get("lock") for e in seen.values()):
        return sorted(out, key=lambda p: p.name)
    if any(e.get("order") != ORDER for e in seen.values()):  # a copy that knows of no long jobs
        return sorted(out, key=_rank)
    return sorted(out, key=lambda p: _rank(p, bool(seen[p].get("long"))))


def _line_file() -> dict:
    """The supervisor's file, {} when there is none or it is too old to go by."""
    got = _read(state_dir() / LINE_FILE)
    at = got.get("at")
    if not isinstance(at, (int, float)) or clock() - at > LINE_STALE_S:
        return {}
    return (
        got if all(isinstance(got.get(k), dict) for k in ("cards", "branches", "members")) else {}
    )


def _released(entry: dict) -> bool:
    """Is the job on the commit somebody holds the turn to ship for (foundry/ship/turn.py)?"""
    key, sha = str(entry.get("turn") or ""), str(entry.get("sha") or "")
    if not key or not sha:
        return False
    holder = _read(state_dir() / f"turn-{key}.json").get("holder")
    if not isinstance(holder, dict):
        return False
    held = str(holder.get("sha") or "")
    if len(held) < 7 or not sha.startswith(held):
        return False
    if holder.get("kind") == "ship":
        return _locked(state_dir() / f"turn-{holder.get('token')}.lock")
    return clock() < float(holder.get("until") or 0)


def _marked(entry: dict, line: dict) -> bool:
    """Was the job started with `--card` of its team's marked release? Never by branch, agent or team: while a release is
    checked the team's other tests stay what they are."""
    card = line.get("cards", {}).get(str(entry.get("card") or ""))
    if not card:  # no card named, or it is done
        return False
    mark = _read(state_dir() / MARK_FILE).get(str(card.get("team")))
    return (
        isinstance(mark, dict)
        and mark.get("card") == entry["card"]
        and clock() - float(mark.get("at") or 0) < MARK_S
    )


def mark_release(card: str) -> tuple[int, str]:
    """`agent-job release`: the team lead names the card of the release being checked; "" takes the team's mark away."""
    line = _line_file()
    if not line:
        return 2, "the card list from the hub is missing or older than 15 minutes: nothing changed"
    me = os.environ.get("AGENT_TEAM_AGENT", "")
    leads = line.get("leads", {})
    if card:
        team = str((line["cards"].get(card) or {}).get("team") or "")
        if not team:
            return 2, "not an open card of a team on this host: nothing marked"
    else:
        team = next((t for t, who in leads.items() if who == me), "")
    if not me or leads.get(team) != me:
        return 2, "only the team's lead marks a release: nothing changed"
    path = state_dir() / MARK_FILE
    marks = _read(path)
    marks.pop(team, None)
    if card:
        marks[team] = {"card": card, "at": clock(), "by": me}
    tmp = path.with_suffix(f".{os.getpid()}")
    tmp.write_text(json.dumps(marks))
    tmp.replace(path)
    if not card:
        return 0, "no card of the team is marked as a release"
    return (
        0,
        f"marked: test and build jobs started with --card {card} count as the release, for 6 h or until the card is done",
    )


def _card_of(entry: dict, line: dict) -> str:
    """`--card`, else the card the hub has for the branch, else the one its last commit names if that is still open, else the card
    this member took up last and has in progress."""
    bound = line.get("branches", {}).get(str(entry.get("repo")), {})
    if said := entry.get("card") or bound.get(str(entry.get("branch"))):
        return str(said)
    committed = str(entry.get("commit_card") or "")
    if committed in line.get("cards", {}):
        return committed
    return str(line.get("doing", {}).get(str(entry.get("who"))) or committed)


def _line_rank(ticket: Path, entry: dict, line: dict, served: dict) -> tuple[tuple, str]:
    """(place in the order by card, why), worked out from what is on record now."""
    stamp = _stamp(ticket)
    card = line.get("cards", {}).get(_card_of(entry, line)) or {}
    who = str(entry.get("who"))
    turn = float(
        served.get(line.get("members", {}).get(who, who)) or 0
    )  # the team served longest ago goes first
    long = int(bool(entry.get("long")))
    if _stopped(ticket):
        return (9, 0, 0, stamp), "stopped"
    if mark := card.get("urgent"):
        return (
            0,
            int(mark != "owner"),
            0,
            stamp,
        ), f"urgent ({'Ayman' if mark == 'owner' else 'lead'})"
    if clock() - stamp >= _setting("AGENT_JOBS_AGE_S", AGE_S, 60, 10**6):
        return (1, 0, 0, stamp), "waited over 1 h"
    if line and (_released(entry) or _marked(entry, line)):
        return (2, 0, turn, stamp), "release"
    if card.get("waited"):
        return (3, 0, turn, stamp), "others wait on its card"
    return (4, long, turn, stamp), "the rest, long" if long else "the rest, short"


def _said_of_line(pool: str, waiting: list[Path], mine: Path) -> dict:
    """What the door's line says of the order by card as this job takes its slot: its own card and rank, how many waited, and
    who the order would have picked when that is another. Notes which team was served, for the next time."""
    entries = {p: _read(p) for p in waiting}
    line = _line_file()
    turns = _read(state_dir() / "line-turns.json")
    served = dict(turns.get(pool) or {}) if isinstance(turns.get(pool), dict) else {}
    ranked = {p: _line_rank(p, e, line, served) for p, e in entries.items()}
    me = entries.get(mine) or {}
    out: dict = {
        "card": _card_of(me, line) or None,
        "rank": ranked[mine][1],
        "waiting": len(entries),
        "would": None,
    }
    if not line:
        out["line_file"] = "missing or old"
    if any(e.get("v", 0) < VERSION for e in entries.values()):
        out["old_copy"] = True  # the old order holds for all, so it would pick what ran
    elif (best := min(entries, key=lambda p: ranked[p][0])) != mine:
        other = entries[best]
        out["would"] = {
            "who": other.get("who"),
            "card": _card_of(other, line) or None,
            "rank": ranked[best][1],
        }
    who = str(me.get("who"))
    turns[pool] = {**served, line.get("members", {}).get(who, who): clock()}
    path = state_dir() / "line-turns.json"
    tmp = path.with_suffix(f".{os.getpid()}")
    tmp.write_text(json.dumps(turns))
    tmp.replace(path)
    return out


def _static_first(command: list[str]) -> int:
    """`make static` before a full check queues: 0 = go on. Not while memory is critical, and only where the Makefile has it."""
    try:
        has = any(line.startswith("static:") for line in Path("Makefile").read_text().splitlines())
    except (OSError, ValueError):
        return 0
    if not has or not _is_full_check(command) or memory_pressure() >= 4:
        return 0
    with open(
        state_dir() / "static.lock", "w"
    ) as one:  # one at a time: several type checks at once fill the memory
        fcntl.flock(one, fcntl.LOCK_EX)
        rc = subprocess.run([command[0], "static"]).returncode
    if rc:
        _say(
            "not queued: `make static` failed (above). Fix that first; the full check would stop at the same place."
        )
    return rc


def _make_ticket(path: Path, entry: dict) -> int:
    """Written and locked beside the queue, then moved in: nobody ever sees it unlocked. Returns the open lock."""
    tmp = state_dir() / f".{path.name}.new"
    fd = os.open(tmp, os.O_RDWR | os.O_CREAT | os.O_TRUNC, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    os.write(fd, json.dumps({**entry, "lock": True}).encode())
    tmp.replace(path)
    return fd


def _update_ticket(path: Path, entry: dict) -> None:
    """In place: a new file would not carry the waiter's lock."""
    with contextlib.suppress(OSError), open(path, "r+") as f:
        f.write(json.dumps(entry))
        f.truncate()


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


def _slot_taken(slot: str) -> bool:
    fd = _try_lock(slot)
    if fd is not None:
        os.close(fd)
    return fd is None


def _room_beside_drill(pool: str, mine: str = "") -> bool:
    """A drill counts as one test: may one of `pool` start as far as that goes? `mine`: a test slot this job took just now. One
    test may always run, and a test that the drill itself starts is the drill."""
    if pool not in (HEAVY, DRILL):
        return True
    tests = sum(_slot_taken(n) for n in _all_names(HEAVY) if n != mine)
    beside = max(1, len(slot_names(HEAVY)) - 1)
    if pool == DRILL:
        return tests <= beside
    return tests < beside or DRILL in _held() or not (_slot_taken(DRILL) or _slot_taken(DRILL_NEXT))


def _held() -> dict[str, int]:
    """The lanes a surrounding job of ours holds NOW. A value left in the environment of something that outlived its job names a
    pid that no longer holds the lane, so it counts for nothing."""
    out = {}
    for part in os.environ.get(HELD, "").split(","):
        slot, _, pid = part.partition("=")
        if (
            slot.split("-")[0] in (*POOLS, DOCKER)
            and pid.isdigit()
            and holder(slot).get("pid") == int(pid)
        ):
            out[slot] = int(pid)
    return out


def _label(entry: dict) -> str:
    since = int(clock() - float(entry.get("since") or clock()))
    urgent = "[urgent] " if entry.get("urgent") else ""
    return f"{entry.get('who', '?')}: {urgent}{entry.get('what', '?')} ({since}s)"


def _say(text: str) -> None:
    print(f"agent-job: {text}", file=sys.stderr, flush=True)


def _note_wait(entry: dict, why: str) -> None:
    """The wait so far, in the same file the finished jobs are in (the hub merges the overlapping spans)."""
    with contextlib.suppress(Exception), open(state_dir() / "waits.jsonl", "a") as f:
        line = {
            "who": entry.get("who", "?"),
            "lane": entry.get("lane", "?"),
            "queued": entry.get("since"),
            "started": clock(),
        }
        f.write(json.dumps({**line, "waiting": why}) + "\n")


def _needs_docker(command: list[str]) -> bool:
    """A full check, also one a shell was told to run: it starts its own databases in Docker."""
    return _is_full_check(command) or "make check" in _steps(_script(command))


def _output(args: list[str]) -> str | None:
    """What a Docker or colima command printed; None when it did not succeed in time."""
    env = os.environ | {"PATH": f"{os.environ.get('PATH', os.defpath)}:{os.path.dirname(args[0])}"}
    try:
        done = subprocess.run(args, capture_output=True, text=True, errors="replace", timeout=DOCKER_TIMEOUT_S, check=False, env=env, stdin=subprocess.DEVNULL)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def docker_free_mb() -> int | None:
    """MB a program in Docker's machine can still get; None when it cannot be told (no colima, stopped, no answer)."""
    if fake := os.environ.get("AGENT_JOBS_DOCKER_FREE_FILE"):  # tests: a file holding the MB
        try:
            return int(Path(fake).read_text())
        except (OSError, ValueError):
            return None
    if os.environ.get(
        "AGENT_JOBS_DIR"
    ):  # a job folder of its own (a test, a drill) reads no real Docker
        return None
    colima = (
        shutil.which("colima") or "/opt/homebrew/bin/colima"
    )  # as hub_teams/resources/docker.py
    if (
        _output([colima, "status"]) is None
    ):  # not running: nothing is asked of it, and nothing starts it
        return None
    for line in (_output([colima, "ssh", "--", "free", "-m"]) or "").splitlines():
        cells = line.split()
        if len(cells) >= 7 and cells[0] == "Mem:" and cells[6].isdigit():
            return int(cells[6])
    return None


def _largest_containers() -> str:
    """ "name 264MiB, other 90MiB": the two that hold most; "" when Docker does not say."""
    docker = shutil.which("docker") or "/opt/homebrew/bin/docker"
    unit = {"KiB": 1 / 1024, "MiB": 1.0, "GiB": 1024.0}
    got = []
    for line in (_output([docker, "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}"]) or "").splitlines():  # fmt: skip
        name, _, usage = line.partition(" ")
        if m := re.match(r"([\d.]+)(KiB|MiB|GiB)", usage):
            got.append((float(m[1]) * unit[m[2]], f"{name[:40]} {m[1]}{m[2]}"))
    return ", ".join(text for _, text in sorted(got, reverse=True)[:2])


def _slot_free(pool: str) -> bool:
    """A job of this lane could start now, as far as slots go (`_wait_turn` takes them by the same rule)."""
    if not _room_beside_drill(pool):
        return False
    for i, name in enumerate(slot_names(pool)):
        if i and free_memory_pct() < _setting("AGENT_JOBS_MIN_FREE_PCT", 50, 1, 99):
            break
        if not holder(name):
            return True
    return False


def _docker_line() -> list[Path]:
    """The tickets of the Docker turn, the next one first: one that could start now (or the release's check), then urgent (or an
    hour old), then the release, then by arrival. A job that only waits for its lane's slot would hold the turn for nothing."""
    line = _line_file()
    old = _setting("AGENT_JOBS_AGE_S", AGE_S, 60, 10**6)

    def rank(ticket: Path) -> tuple[bool, bool, bool, bool, float]:
        entry = _read(ticket)
        urgent = ticket.name.count(".") == 2 or clock() - _stamp(ticket) >= old
        release = _released(entry) or _marked(entry, line)
        # never the release's: it must not come to stand behind an ordinary job that may run for an hour
        held = not release and not _slot_free(LANES.get(str(entry.get("lane")), HEAVY))
        return (_stopped(ticket), held, not urgent, not release, _stamp(ticket))

    return sorted(_queue(DOCKER), key=rank)


def _turn_note() -> Path:
    """Who has the Docker turn: written when it is taken, gone when it ends (others read every `*.holder` with a live pid)."""
    return state_dir() / f"{DOCKER}.holder"


def _end_turn(fd: int) -> None:
    _turn_note().unlink(
        missing_ok=True
    )  # while still ours: after the lock is free another may write it
    os.close(fd)


def _docker_turn(ticket: Path) -> int:
    """Block until the Docker turn is this ticket's and Docker's machine has room, or has had none for DOCKER_WAIT_S; returns the
    lock. The ticket says why it waits; it stays in the line until its job starts."""
    said, last, noted, looked = "", 0.0, 0.0, -1e18
    entry = _read(ticket)
    need = _setting("AGENT_JOBS_DOCKER_NEED_MB", DOCKER_NEED_MB, 0, 10**6)
    longest = _setting("AGENT_JOBS_DOCKER_WAIT_S", DOCKER_WAIT_S, 0, 86400)
    why = short = ""
    while True:
        line = _docker_line()
        if other := holder(DOCKER):
            short = (
                f"Docker is in use by {other.get('who', '?')}: {str(other.get('what', '?'))[:80]}"
            )
            why = short
        elif line and line[0] != ticket:
            why = short = "waiting in line for Docker"
        elif clock() - looked >= _setting("AGENT_JOBS_DOCKER_LOOK_S", DOCKER_LOOK_S, 0, 600):
            looked = clock()
            if (
                fd := _try_lock(DOCKER)
            ) is None:  # taken this moment: the holder is named at the next look
                looked = -1e18
                time.sleep(POLL_S)
                continue
            _turn_note().write_text(json.dumps(entry))
            free = docker_free_mb()
            if free is None or free >= need:
                return fd
            waited = clock() - float(entry.setdefault("short_since", clock()))
            if waited >= longest:
                _say(
                    f"starting anyway: Docker has {free} MB free after {round(waited / 60)} min, about {need} MB is what this needs"
                )
                return fd
            _end_turn(fd)
            largest = _largest_containers()
            short = "holding: Docker is short of memory"
            why = f"holding: Docker has {free} MB free, about {need} needed" + (
                f" (largest: {largest})" if largest else ""
            )
        if entry.get("why") != why:
            entry["why"], entry["why_since"] = why, clock()
            _update_ticket(ticket, entry)
        if clock() - noted >= WAIT_NOTE_EVERY_S:
            noted = clock()
            _note_wait(entry, short)
        if short != said or clock() - last >= SAY_EVERY_S:
            said, last = short, clock()
            _say(why)
        time.sleep(POLL_S)


_AWAY_PLAIN = re.compile(
    r"-q|-qq|-x|-v|-vv|-s|-ra|-rs|--timeout=\d{1,4}|--durations=\d{1,3}|--tb=(short|long|line|no|native|auto)"
)
_AWAY_WORDS = re.compile(r"[\w .()-]{1,200}")
_AWAY_PATH = re.compile(r"tests(/[\w-][\w.-]*)+(::[\w.,:\[\] -]{1,200})?")


_HERE_ONLY = re.compile(
    r"mark\s*\.\s*(macos|serial)\b|browser_page|\bfind_browser\b|testcontainers|docker_env"
)


def away_args(command: list[str]) -> tuple[list[str], str]:
    """The pytest arguments of a command another computer may run, or ([], why not). Everything not known here is refused: the
    other computer asks the same question again and builds its own command from the answer."""
    words = list(command)
    if os.path.basename(words[0] if words else "") == "uv" and words[1:2] == ["run"]:
        words = words[2:]
        while words and words[0].startswith("-"):
            if words[0] == "--directory" and len(words) > 1:
                words = words[2:]
            elif words[0] in ("--frozen", "--locked", "--no-sync", "-q", "--quiet"):
                words = words[1:]
            else:
                return [], "an option of uv that is not known here"
    program = os.path.basename(words[0]) if words else ""
    if re.fullmatch(r"python[\d.]*", program) and words[1:3] == ["-m", "pytest"]:
        words = words[3:]
    elif program == "pytest":
        words = words[1:]
    else:
        return [], "not a plain pytest command"
    out, paths = [], 0
    while words:
        word, rest = words[0], words[1:]
        if word in ("-p", "-k", "-n") and rest:
            fine = {"-p": rest[0] == "no:cacheprovider", "-k": bool(_AWAY_WORDS.fullmatch(rest[0]))}
            if not fine.get(word, bool(re.fullmatch(r"auto|\d{1,2}", rest[0]))):
                return [], f"a value of {word} that is not known here"
            # how many workers is the other computer's own question
            out, words = out if word == "-n" else [*out, word, rest[0]], rest[1:]
            continue
        if _AWAY_PATH.fullmatch(word) and ".." not in word.split("::")[0]:
            paths += 1
        elif not _AWAY_PLAIN.fullmatch(word):
            return [], "an argument of pytest that is not known here"
        out, words = [*out, word], rest
    return (out, "") if paths else ([], "no test files named")


def _git(folder: str, *args: str) -> str | None:
    try:
        done = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, timeout=5)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def repo_name(folder: str) -> str:
    """`owner/name` of the checkout's origin; "" when it has none. Never the address: it can hold a password."""
    found = re.search(
        r"[/:]([\w.-]+/[\w.-]+?)(\.git)?/?$", _git(folder, "remote", "get-url", "origin") or ""
    )
    return found[1] if found else ""


def _may_go(command: list[str], entry: dict, docker: bool) -> tuple[dict, str]:
    """What another computer needs to run this job, or ({}, why it stays here)."""
    if entry.get("lane") != "test" or docker:
        return {}, "not a plain test job"
    args, why = away_args(command)
    if not args:
        return {}, why
    if os.environ.get(AWAY_HERE) == "1" or (os.environ.get("PYTEST_ADDOPTS") or "").strip():
        return {}, f"{AWAY_HERE} or PYTEST_ADDOPTS is set"
    if _released(entry) or _marked(entry, _line_file()):
        return {}, "a release is decided here"
    folder = Path(_run_folder(command)).resolve()
    if _git(str(folder), "rev-parse", "--show-prefix") != "":
        return {}, "not at the top of a checkout"
    for path in (folder / a.split("::")[0] for a in args if a.startswith("tests/")):
        files = sorted(path.rglob("*.py")) if path.is_dir() else [path]
        if not files or not all(f.is_file() for f in files):
            return {}, "no such test file"
        for f in files:
            if _HERE_ONLY.search(f.read_text(errors="replace")):
                return {}, "a macOS, browser, Docker or serial test"
    sha, repo = _git(str(folder), "rev-parse", "HEAD") or "", repo_name(str(folder))
    if not re.fullmatch(r"[0-9a-f]{40}", sha) or not repo:
        return {}, "no commit or no remote"
    if not _clean(str(folder)):
        return {}, "changes that are not committed"
    if not _git(str(folder), "branch", "-r", "--contains", sha):
        return {}, "the commit is not pushed"
    return {"repo": repo, "commit": sha, "args": args}, ""


def away_setting() -> tuple[str, str]:
    """(off | practice | on, the machine)."""
    got = _read(state_dir() / AWAY_FILE)
    mode, machine = str(got.get("mode")), str(got.get("machine"))
    return (
        (mode, machine)
        if mode in ("practice", "on") and MACHINE.fullmatch(machine)
        else ("off", "")
    )


class _DoneThere(Exception):
    """Another computer ran this waiting job, and it was green."""

    def __init__(self, ran_s: float, offered: float) -> None:
        super().__init__()
        self.ran_s, self.offered = ran_s, offered


class _Away:
    """One waiting job and the other computer. It never delays the turn here and never costs the job anything."""

    def __init__(self, command: list[str], entry: dict, docker: bool) -> None:
        self.command, self.entry, self.docker = command, entry, docker
        self.looked = self.touched = self.offered = 0.0
        self.offer: Path | None = None
        self.job: dict = {}
        self.over = False  # nothing more to ask: it stays here

    def look(self) -> None:
        """Called on every pass of the wait. Raises `_DoneThere` when the job is done; any other trouble ends the asking."""
        if self.over or clock() - self.looked < AWAY_LOOK_S:
            return
        self.looked = clock()
        try:
            self._look()
        except _DoneThere:
            raise
        except Exception as e:  # noqa: BLE001
            _say(
                f"another computer could not be asked: {type(e).__name__}; the job stays in line here"
            )
            self.end()

    def _look(self) -> None:
        mode, machine = away_setting()
        if self.offer is None:
            if mode == "off" or clock() - self.entry["since"] < _setting("AGENT_JOBS_AWAY_AFTER_S", AWAY_AFTER_S, 0, 86400):  # fmt: skip
                return
            job, why = _may_go(self.command, self.entry, self.docker)
            _door_line({"at": clock(), "pid": os.getpid(), "who": self.entry.get("who"), "away": machine, "mode": mode,
                        "could": bool(job), "why_not": why or None})  # fmt: skip
            if not job or mode != "on":
                self.over = True
                return
            folder = state_dir() / AWAY_DIR
            folder.mkdir(mode=0o700, exist_ok=True)
            ident = hashlib.sha256(os.urandom(32)).hexdigest()[:32]
            offer = folder / f"{ident}.json"
            self._write(offer, {"id": ident, "machine": machine, "at": clock(), **job})
            self.offer, self.job, self.offered = offer, job, clock()
            self.touched = self.offered
            _say(f"offered to {machine}; the place in line here is kept")
            return
        if mode != "on":
            return self.end()
        if clock() - self.touched >= AWAY_TOUCH_S:
            os.utime(self.offer)  # somebody still waits for it
            self.touched = clock()
        got = _read(self.offer.with_suffix(".answer"))
        if got.get("state") != "done":
            return
        rc, tail = got.get("rc"), str(got.get("tail") or "")
        if rc == 0 and type(rc) is int:
            if _may_go(self.command, self.entry, self.docker)[0] != self.job:
                _say(f"green on {machine}, but this checkout has changed since: the job runs here")
                return self.end()
            print(tail, flush=True)
            _say(f"green on {machine} at {self.job['commit'][:12]}; not run here")
            self.end()
            raise _DoneThere(float(got.get("ran_s") or 0), self.offered)
        red = "; ".join(x[:160] for x in tail.splitlines() if x.startswith(("FAILED", "ERROR")))[
            :600
        ]
        _say(
            f"not green on {machine} ({red or got.get('why') or f'exit {rc}'}): that is not believed, the job runs here"
        )
        self.end()

    @staticmethod
    def _write(path: Path, doc: dict) -> None:
        tmp = path.with_suffix(f".{os.getpid()}")
        tmp.write_text(json.dumps(doc))
        tmp.replace(path)

    def end(self) -> None:
        """Take the offer back: whoever runs it there is told to stop."""
        self.over = True
        if self.offer is not None:
            self.offer.unlink(missing_ok=True)
            self.offer.with_suffix(".answer").unlink(missing_ok=True)


def away_said() -> str:
    """`agent-job away`: the setting, and what the last waits would have given."""
    mode, machine = away_setting()
    out = [f"another computer for waiting tests: {mode}" + (f" ({machine})" if machine else "")]
    could, why = 0, {}
    with contextlib.suppress(OSError):
        for line in (state_dir() / "door.jsonl").read_text().splitlines():
            if '"could"' not in line:
                continue
            with contextlib.suppress(ValueError):
                d = json.loads(line)
                could += bool(d.get("could"))
                if d.get("why_not"):
                    why[d["why_not"]] = why.get(d["why_not"], 0) + 1
    if could or why:
        out.append(f"jobs that waited long enough: {could + sum(why.values())}, could go: {could}")
        out += [f"  stays here {n}x: {w}" for w, n in sorted(why.items(), key=lambda x: -x[1])]
    return "\n".join(out)


class _Outranked(Exception):
    """The Docker turn this job holds is due to another: it goes back to the Docker line."""


def _wait_turn(pool: str, ticket: Path, waited: list[Path] | None = None, outranked: Callable[[], bool] | None = None, away: _Away | None = None, beside: Callable[[], int | None] | None = None) -> tuple[int, str]:  # fmt: skip
    """Block until this ticket is next, the machine has room (heavy lane) and a slot is ours; returns (lock fd, slot name) and
    puts into `waited` the tickets that waited then. While it waits, the ticket says why and since when. Raises `_Outranked` when
    `outranked` says that the Docker turn this job holds is due to another, and `_DoneThere` when another computer was faster.
    `beside`: asked while no slot is ours; its lock is that of the place for short jobs."""
    said, last, noted = "", 0.0, 0.0
    names = slot_names(pool)
    entry = _read(ticket)
    place: int | None = None  # a drill's hold on the place the next test makes
    while True:
        gone = outranked is not None and outranked()
        queue = _queue(pool)
        if place is not None and (gone or not queue or queue[0] != ticket):
            os.close(place)
            place = None
        if gone:
            raise _Outranked
        why = ""
        if not queue or queue[0] != ticket:
            short = "waiting in line"
            why = (
                f"waiting: {queue.index(ticket) if ticket in queue else len(queue)} ahead"
                + _running_text(pool)
            )
        elif pool == SHORT and _check_goes_first():
            why = short = "waiting: a full check goes first"
        elif pool in NICED and (level := memory_pressure()) >= (4 if pool == SHORT else 2):
            why = short = f"holding: memory pressure is {'critical' if level >= 4 else 'warn'}"
        elif pool in NICED and (full := low_disk()):
            why, short = full, "holding: disk is low"
        elif (pool == DRILL and place is None and (place := _try_lock(DRILL_NEXT)) is None) or not _room_beside_drill(pool):  # fmt: skip
            short = "waiting: a drill and the tests beside it leave no room"
            why = short + _running_text(HEAVY)
        else:
            for i, name in enumerate(names):
                if i and free_memory_pct() < _setting("AGENT_JOBS_MIN_FREE_PCT", 50, 1, 99):
                    break
                fd = _try_lock(name)
                if fd is not None and not _room_beside_drill(pool, name):
                    os.close(fd)  # a drill took the place in this very moment
                    break
                if fd is not None:
                    if waited is not None:
                        waited[:] = queue
                    if place is not None:
                        os.close(place)
                    return fd, name
            short = "waiting: no free slot"
            why = short + _running_text(pool)
        if beside and (fd := beside()) is not None:
            return fd, SHORT
        if entry.get("why") != short:
            entry["why"], entry["why_since"] = short, clock()
            if not short.startswith(MEMORY_HELD):
                entry.pop("held_since", None)
            else:
                entry.setdefault("held_since", clock())  # warn to critical and back is one hold
            _update_ticket(ticket, entry)
            noted = 0.0
        if clock() - noted >= WAIT_NOTE_EVERY_S:
            noted = clock()
            _note_wait(entry, short)
            try:  # it must never cost the waiting job its turn
                ask_idle(pool)
            except Exception as e:  # noqa: BLE001
                _say(f"the owner of an idle job could not be asked: {type(e).__name__}")
            try:
                if "held_since" in entry:
                    ask_memory(float(entry["held_since"]))
            except Exception as e:  # noqa: BLE001
                _say(f"nobody could be asked about memory: {type(e).__name__}")
        key = why.split(";")[0].split("(")[0]
        if key != said or clock() - last >= SAY_EVERY_S:
            said, last = key, clock()
            _say(why)
        if away:
            away.look()
        time.sleep(POLL_S)


def oldest_wait() -> dict | None:
    """The job of this host that has waited longest, for the supervisor's report; None when nothing waits."""
    waiting = [e for pool in [*POOLS, DOCKER] for p in _queue(pool) if (e := _read(p)).get("since")]
    if not waiting:
        return None
    e = min(waiting, key=lambda x: float(x["since"]))
    # the oldest may only be "waiting in line": when memory holds the head of a queue, that is the reason to report
    held = next((str(x.get("why")) for x in waiting if str(x.get("why", "")).startswith(MEMORY_HELD)), "")  # fmt: skip
    return {
        "who": str(e.get("who", "?")),
        "lane": str(e.get("lane", "?")),
        "since": int(float(e["since"])),
        "waited_s": int(clock() - float(e["since"])),
        "why": held or str(e.get("why", "")),
    }


def _running(pool: str) -> list[dict]:
    return [{**h, "slot": n} for n in _all_names(pool) if (h := holder(n))]


def _running_text(pool: str) -> str:
    running = _running(pool)
    return f"; running now {', '.join(_label(e) for e in running)}" if running else ""


def _durations(pool: str) -> list[float]:
    try:
        return [float(x) for x in json.loads((state_dir() / f"{pool}.durations").read_text())][-20:]
    except (OSError, ValueError, TypeError):
        return []


def _remember(pool: str, seconds: float) -> None:
    with contextlib.suppress(OSError):  # only for the estimate: never fails a job
        (state_dir() / f"{pool}.durations").write_text(
            json.dumps([*_durations(pool), round(seconds, 1)][-20:])
        )


def _history(
    entry: dict, queued: float, started: float, ended: float, rc: int, session: bool
) -> None:
    """HUB-WAIT-METRICS: one line per finished job in $STATE/waits.jsonl: who queued when, started when, ended when. The hub reads it
    (this host only) to tell time spent waiting in the queue from time spent working. `session`: a Claude Code session ran it, whose hook then has something to report (hub/gates/recorder.py).
    Nothing about the command beyond its lane."""
    try:
        with open(state_dir() / "waits.jsonl", "a") as f:
            f.write(
                json.dumps(
                    {
                        "who": entry.get("who", "?"),
                        "lane": entry.get("lane", "?"),
                        "queued": queued,
                        "started": started,
                        "ended": ended,
                        "rc": rc,
                        "session": session,
                    }
                )
                + "\n"
            )
    except Exception:  # noqa: BLE001  a history line must never fail a job
        pass


def _memory_kb(pid: int, rss_kb: int) -> int:
    """What the process holds, compressed or swapped included: the macOS footprint, on Linux resident plus swapped. The
    resident size `ps` gave when neither can be read."""
    try:
        status = Path(f"/proc/{pid}/status")
        if status.exists():
            kb = dict(x.split(":", 1) for x in status.read_text().splitlines() if ":" in x)
            return int(kb["VmRSS"].split()[0]) + int(kb.get("VmSwap", "0").split()[0])
        buf = ctypes.create_string_buffer(96)  # struct rusage_info_v0; ri_phys_footprint at 72
        if _libproc().proc_pid_rusage(pid, 0, buf) == 0:
            return ctypes.c_uint64.from_buffer(buf, 72).value // 1024
    except (OSError, ValueError, KeyError, IndexError, AttributeError):
        pass
    return rss_kb


def tree_memory_mb(root: int, naming: str = "") -> int:
    """Memory (MB) of the job: its process group and everything below it; 0 when ps fails. Not the resident size alone: under
    pressure the OS compresses or swaps a waiting process at once, and it would look almost empty just when it matters.
    `naming`: a folder; a process whose command line names it counts too, with what is below it (a drill starts its services
    through launchd, outside its own tree)."""
    try:
        r = subprocess.run(
            ["ps", "-axww", "-o", "pid=,ppid=,pgid=,rss=,command="],
            capture_output=True, text=True, errors="replace", timeout=10,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return 0
    kids: dict[int, list[int]] = {}
    rss: dict[int, int] = {}
    mine = {root}
    for line in r.stdout.splitlines():
        cells = line.split(None, 4)
        try:
            pid, ppid, pgid, kb = (int(x) for x in cells[:4])
        except ValueError:
            continue
        rss[pid] = kb
        kids.setdefault(ppid, []).append(pid)
        if pgid == root or (naming and len(cells) == 5 and naming in cells[4]):
            mine.add(pid)
    todo = list(mine)
    while todo:
        for k in kids.get(todo.pop(), []):
            if k not in mine:
                mine.add(k)
                todo.append(k)
    return sum(_memory_kb(p, rss.get(p, 0)) for p in mine) // 1024


def _peaks(lane: str) -> list[int]:
    try:
        return [int(x) for x in json.loads((state_dir() / f"{lane}.peaks").read_text())][-20:]
    except (OSError, ValueError, TypeError):
        return []


def _leave_result(command: list[str], rc: int, started: float, session: str = "") -> None:
    """EVIDENCE-GATES: inside Claude Code, the job's true exit is left for that session's hook to report (a background run has no
    exit code the hook can see). On this machine only, readable by this user only; nothing is sent from here. A result that
    cannot be left is said, never swallowed."""
    sid = session or os.environ.get(SESSION, "")
    if not sid or not all(c.isalnum() or c in "-_" for c in sid) or len(sid) > 100:
        return
    try:
        folder = Path(
            os.environ.get("HUB_SESSION_DIR") or "~/.local/state/agent-hub/sessions"
        ).expanduser()
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        text = shlex.join(command)
        if addopts := os.environ.get(
            "PYTEST_ADDOPTS", ""
        ).strip():  # part of what ran: it can narrow it
            text = f"PYTEST_ADDOPTS={shlex.quote(addopts)} {text}"
        entry = {
            # a cut command ends with the mark that says so: it then proves nothing
            "cmd": text if len(text) <= 4000 else text[:3999] + "\u2026",
            "exit": rc,
            "cwd": os.getcwd(),
            "started": started,
        }
        _add_line(folder / f"jobs-{sid}.jsonl", json.dumps(entry))
    except OSError as e:
        _say(f"the result (exit {rc}) could not be left for the hub's ledger: {e.strerror or e}")


LEAVE_S = 3.0  # how long a finished job waits for the file's reader


def _add_line(path: Path, line: str) -> None:
    """Add a line to a file whose reader renames it before it reads: written under the file's lock, and only while the file is
    still the one of that name, else the line would land behind the reader's back."""
    for _ in range(20):
        fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "rb+") as f:
            end = time.monotonic() + LEAVE_S
            while (
                time.monotonic() < end
            ):  # then without it: a reader that hangs must not hold the job
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.02)
            try:
                same = os.stat(path).st_ino == os.fstat(fd).st_ino
            except FileNotFoundError:
                same = False
            if not same:
                continue
            size = f.seek(0, os.SEEK_END)
            if size:
                f.seek(size - 1)
            cut = size and f.read(1) != b"\n"  # a writer that was killed: its line stays its own
            f.write(b"\n" * bool(cut) + line.encode() + b"\n")
            return
    raise OSError("the file keeps moving")


def _group_left(pgid: int) -> list[tuple[int, str]]:
    """(pid, command) of every process still in this process group (the job's leader is gone: these are what it left behind)."""
    try:
        r = subprocess.run(["ps", "-axww", "-o", "pid=,pgid=,command="], capture_output=True, text=True, errors="replace", timeout=15)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in r.stdout.splitlines():
        f = line.split(None, 2)
        if (
            len(f) == 3
            and f[0].isdigit()
            and f[1].isdigit()
            and int(f[1]) == pgid
            and int(f[0]) != os.getpid()
        ):
            out.append((int(f[0]), f[2]))
    return out


def reap_group(pgid: int, slot: str, grace_s: float = 3.0) -> list[int]:
    """HEADLESS-ORPHAN: when a job ends, what it left running in its process group ends too (a headless browser a test script
    started and never closed outlived it by a day). A test or build job's whole group; a deploy job's group only for headless
    browsers (a deploy may leave a service it started). TERM, then KILL by pid after `grace_s`. The pids ended."""
    left = [(pid, cmd) for pid, cmd in _group_left(pgid) if slot in NICED or "--headless" in cmd]
    for pid, _ in left:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + grace_s
    while left and time.monotonic() < end:
        left = [(p, c) for p, c in left if (p, c) in _group_left(pgid)]
        if left:
            time.sleep(0.1)
    for pid, _ in left:  # still there with the same command: not a reused pid
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)
    return [pid for pid, _ in left]


class _Idle:
    """PRACTICE: says once that a job holds its slot and does nothing while others wait; nothing is stopped and nobody is told
    but who reads the line's log or `status`. Only the job's own processes are seen: work it hands to another program (a
    Docker machine) looks like nothing."""

    def __init__(self, pid: int, slot: str, note: Path, entry: dict) -> None:
        self.pid, self.slot, self.note, self.entry = pid, slot, note, entry
        self.looked, self.since, self.said = clock(), None, False

    def look(self) -> None:
        now = clock()
        if now - self.looked < IDLE_LOOK_S:
            return
        self.looked = now
        cpu = job_cpu([self.pid]).get(self.pid)  # None: `ps` failed, so nothing is known
        if cpu is None or cpu >= IDLE_CPU_PCT:
            self.since = None
            if self.entry.pop("idle_since", None) is not None:
                self.note.write_text(json.dumps(self.entry))
            return
        self.since = now if self.since is None else self.since
        waiting = len(_queue(self.slot))
        if now - self.since < IDLE_AFTER_S or not waiting:
            return
        if "idle_since" not in self.entry:
            self.entry["idle_since"] = self.since
            self.note.write_text(json.dumps(self.entry))
        if not self.said:
            self.said = True
            _door_line({
                "at": now, "pid": os.getpid(), "who": self.entry.get("who"), "card": self.entry.get("card") or None,
                "idle_s": round(now - self.since), "waiting": waiting, "would": "ask its owner",
            })  # fmt: skip


def _hub_dm(agent: str, text: str) -> int:
    """One message to `agent` with this process's own hub token. The HTTP status; 0 = not sent (no token, or no hub)."""
    token = os.environ.get("HUB_TOKEN", "").strip()
    if not token and (path := os.environ.get("HUB_TOKEN_FILE", "").strip()):
        with contextlib.suppress(OSError):
            token = Path(path).read_text().strip()
    url = os.environ.get("HUB_URL", "http://127.0.0.1:8700").rstrip("/")
    parts = urllib.parse.urlsplit(url)
    if not token or (
        parts.scheme != "https" and parts.hostname not in ("127.0.0.1", "localhost", "::1")
    ):
        return 0  # a token never travels in the clear
    req = urllib.request.Request(
        f"{url}/v1/dm/{urllib.parse.quote(agent, safe='')}/messages",
        json.dumps({"body": text}).encode(),
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
            req, timeout=ASK_TIMEOUT_S
        ) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except (OSError, ValueError, http.client.HTTPException):
        return 0


def ask_idle(pool: str) -> None:
    """Called by a job that waits. Switched on (`agent-job ask on`), the owner of a job that `_Idle` marked gets one message;
    the file beside the slot says when, under a lock, so that of all who wait only one sends it."""
    me = os.environ.get("AGENT_TEAM_AGENT")
    if not me or not (state_dir() / ASK_FILE).exists():
        return
    for name in _all_names(pool):
        job = holder(name)
        owner = job.get("who")
        if not owner or "idle_since" not in job or owner == me:  # nobody writes to themselves
            continue
        fd = os.open(state_dir() / f"{name}.asked", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue  # another waiter is sending it now
            try:
                last = json.loads(os.read(fd, 1000) or b"{}")
            except ValueError:
                last = {}
            now, key = clock(), [job.get("pid"), job.get("since")]
            if last.get("job") == key and now - float(last.get("at") or 0) < ASK_AGAIN_S:
                continue
            idle, waiting = round((now - float(job["idle_since"])) / 60), len(_queue(pool))
            status = _hub_dm(
                owner,
                f"agent-job: your {job.get('lane', 'test')} job has held a slot and done nothing for {idle} min while "
                f"{waiting} wait, me among them: `{str(job.get('what', '?'))[:80]}`. If it hangs, end it yourself; if it is "
                "working or only waiting, leave it (a drill goes in `agent-job drill`). Nothing is stopped.",
            )
            if status:  # any answer of the hub, a refusal too: not asked again for an hour
                os.lseek(fd, 0, os.SEEK_SET)
                os.ftruncate(fd, 0)
                os.write(fd, json.dumps({"job": key, "at": now}).encode())
                _door_line(
                    {"at": now, "pid": os.getpid(), "who": me, "asked": owner, "status": status}
                )
        finally:
            os.close(fd)


def _state_of_teams() -> Path:
    """Where the supervisor keeps its files. A job folder of its own (a test, a drill) without TEAMS_STATE_DIR has none of this
    machine's: it must not read the real teams, ask anybody or write into the panel's log."""
    own = os.environ.get("AGENT_JOBS_DIR")
    default = f"{own}/teams-state" if own else "~/.local/state/agent-teams"
    return Path(os.environ.get("TEAMS_STATE_DIR") or default).expanduser()


def _teams() -> dict[str, tuple[str, set[str]]]:
    """{team: (its lead, its member agents)} from the supervisor's registry files. Jarvis is never asked about anything."""
    out = {}
    for f in sorted((_state_of_teams() / "teams").glob("*.json")):
        try:
            members = json.loads(f.read_text())["spec"]["members"]
            ids = {str(m["agent_id"]) for m in members if not str(m["agent_id"]).startswith("jarvis")}  # fmt: skip
            lead = next((str(m["agent_id"]) for m in members if not m.get("parent")), "")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
        out[f.stem] = (lead, ids)
    return out


def _leads() -> list[str]:
    said = os.environ.get("RESOURCES_SWITCH_APPROVERS") or LEADS
    return [a.strip() for a in said.split(",") if a.strip()]


def _resources() -> dict:
    """What the resources program last wrote; {} when it is old or cannot be read."""
    path = _state_of_teams() / "resources.json"
    try:
        if clock() - path.stat().st_mtime > 180:
            return {}
    except OSError:
        return {}
    return _read(path)


def _gb(mb: float) -> str:
    return f"{mb / 1024:.1f} GB"


def stoppable_jobs() -> list[dict]:
    """The running tests and drills a team member could end, biggest first. A release is not one of them, its full check (a test
    job, by the held turn or the lead's mark) included, and neither is a job somebody put ahead of the line as urgent."""
    members = {a for _, ids in _teams().values() for a in ids}
    drills = str(Path(os.environ.get("AGENT_JOBS_DRILL_BASE") or "~/.local/state/agent-infra-drill").expanduser())  # fmt: skip
    out, line = [], _line_file()
    for pool in (HEAVY, DRILL):
        for job in _running(pool):
            who, pid = str(job.get("who", "?")), job.get("pid")
            if who not in members or not isinstance(pid, int):
                continue
            if job.get("urgent") or _released(job) or _marked(job, line):
                continue
            mb = tree_memory_mb(pid, drills if pool == DRILL else "")
            if mb >= WORTH_STOPPING_MB:
                out.append({"who": who, "lane": str(job.get("lane", "test")), "what": str(job.get("what", "?"))[:80], "mb": mb})  # fmt: skip
    return sorted(out, key=lambda j: -j["mb"])


@contextlib.contextmanager
def _asked(name: str) -> Iterator[dict | None]:
    """The record of what was asked when, under a lock: of all who might send, one does. None: another is at it. What the caller
    puts into the record is kept."""
    fd = os.open(state_dir() / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield None
            return
        try:
            record = json.loads(os.read(fd, 100_000) or b"{}")
        except ValueError:
            record = {}
        before = json.dumps(record)
        yield record
        if json.dumps(record) != before:
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, json.dumps(record).encode())
    finally:
        os.close(fd)


def _send(me: str, to: str, text: str) -> int:
    if to == me:  # nobody writes to themselves: the one concerned reads it here
        _say(text.removeprefix("agent-job: "))
        return 200
    return _hub_dm(to, text)


def _practice(would: str) -> None:
    """The line both leads check before this is switched on: door.jsonl, and what the resources panel shows."""
    _say(would)
    _door_line({"at": clock(), "pid": os.getpid(), "would_say": would})
    at = datetime.fromtimestamp(clock()).astimezone().isoformat(timespec="seconds")
    with contextlib.suppress(OSError):
        _add_line(_state_of_teams() / "did.jsonl", json.dumps({"at": at, "what": would[:80], "freed": 0, "practice": True}))  # fmt: skip


def ask_memory(held_since: float) -> None:
    """Called by a job that waits. Memory has held the queue for MEMORY_HOLD_S: the owner of the largest test or drill that can
    stop is asked and both leads hear it in one line; with none, only the leads hear what the largest load is. Switched off
    (no ASK_FILE) it only writes what it would do. Nothing is ever stopped."""
    me = os.environ.get("AGENT_TEAM_AGENT")
    if not me or clock() - held_since < _setting("AGENT_JOBS_MEMORY_HOLD_S", MEMORY_HOLD_S, 0, 86400):  # fmt: skip
        return
    on = (state_dir() / ASK_FILE).exists()
    mode = "on" if on else "practice"
    with _asked(MEMORY_ASKED) as record:
        if record is None or clock() - float(record.get(mode) or 0) < ASK_AGAIN_S:
            return
        held = f"memory has held the queue for {round((clock() - held_since) / 60)} min"
        jobs = stoppable_jobs()
        if jobs:
            job, owner = jobs[0], jobs[0]["who"]
            because = f"its {job['lane']} holds about {_gb(job['mb'])}, the most of what can stop"
            to_owner = (
                f"agent-job: {held}. Your {job['lane']} holds about {_gb(job['mb'])}, the most of what can be stopped: "
                f"`{job['what']}`. If it can be run later, end it yourself; if not, leave it. Nothing is stopped."
            )
            to_leads = (
                f"agent-job: {held}; asked {owner} about a {job['lane']} holding {_gb(job['mb'])}."
            )
            would = f"would ask {owner} because {because} ({held})"
        else:
            top = next((r for r in _resources().get("owners") or [] if r.get("kind") != "other"), None)  # fmt: skip
            large = f"; the largest load is {top['owner']} ({_gb(top['bytes'] / 2**20)})" if top else ""  # fmt: skip
            owner, to_owner = "", ""
            to_leads = f"agent-job: {held} and no running test or drill can be stopped{large}."
            would = f"would tell the leads: nothing can be stopped{large} ({held})"
        if not on:
            record[mode] = clock()
            _practice(would)
            return
        sent = [_send(me, owner, to_owner)] if owner else []
        sent += [_send(me, lead, to_leads) for lead in _leads() if lead != owner]
        if any(sent):  # any answer of the hub, a refusal too: not asked again for an hour
            record[mode] = clock()
            _door_line({"at": clock(), "pid": os.getpid(), "who": me, "asked": owner or "leads", "status": sent[0]})  # fmt: skip


def ask_left() -> None:
    """Called as a job starts. What a member left running and is a day old (resources.json `leftovers`): its owner is asked once a
    day. A thing marked with `agent-job stays` is left alone until that time. Nothing is closed."""
    me = os.environ.get("AGENT_TEAM_AGENT")
    if not me:
        return
    teams = _teams()
    members = {a for _, ids in teams.values() for a in ids}
    stays = _read(state_dir() / STAYS_FILE)
    old: dict[str, list[dict]] = {}
    for x in _resources().get("leftovers") or []:
        owner = str(x.get("owner"))
        owner = teams[owner][0] if owner in teams else owner  # a team's folder: its lead
        if owner in members and int(x.get("age_s") or 0) >= LEFT_AGE_S and float(stays.get(str(x.get("id"))) or 0) <= clock():  # fmt: skip
            old.setdefault(owner, []).append(x)
    if not old:
        return
    on = (state_dir() / ASK_FILE).exists()
    with _asked("left.asked") as record:
        if record is None:
            return
        for owner, rows in old.items():
            key = f"{'on' if on else 'practice'}:{owner}"
            if clock() - float(record.get(key) or 0) < LEFT_AGAIN_S:
                continue
            what = "; ".join(f"{x.get('what')} [{x.get('id')}], {int(x['age_s']) // 86400} d old" for x in rows[:3])  # fmt: skip
            if not on:
                record[key] = clock()
                _practice(f"would ask {owner} because {len(rows)} of theirs left running are over a day old: {what}")  # fmt: skip
            elif _send(me, owner, f"agent-job: still running and over a day old, started by you: {what}. Close what you no "
                       "longer need. One that must stay: `agent-job stays <id> +12h`. Nothing is closed for you."):  # fmt: skip
                record[key] = clock()


def mark_stays(ident: str, until: str) -> tuple[int, str]:
    """`until`: +12h, +3d, an ISO time, or --off. Kept until it passes."""
    stays = {k: v for k, v in _read(state_dir() / STAYS_FILE).items() if float(v) > clock()}
    if until == "--off":
        stays.pop(ident, None)
        text = f"{ident}: no longer marked"
    else:
        try:
            if m := re.fullmatch(r"\+(\d{1,3})([hd])", until):
                at = clock() + int(m[1]) * (3600 if m[2] == "h" else 86400)
            else:
                at = datetime.fromisoformat(until).timestamp()
        except ValueError:
            return 2, "the time is +12h, +3d or like 2027-01-03T09:00"
        stays[ident] = at
        text = f"{ident} stays until {datetime.fromtimestamp(at).astimezone():%a %d %b %H:%M %Z}"
    (state_dir() / STAYS_FILE).write_text(json.dumps(stays))
    return 0, text


def _finish(
    child: subprocess.Popen, lane: str, started: float, watch: Callable[[], None] | None = None
) -> tuple[int, int]:
    """(exit code, peak memory in MB). A job that passes its lane's limit is stopped, the whole process group, and reported as 124;
    a short one also when it passes its memory."""
    most = _setting("AGENT_JOBS_SHORT_MB", SHORT_MB, 1, 10**6) if lane == SHORT else None
    limit = _setting(f"AGENT_JOBS_{lane.upper()}_LIMIT_S", LIMIT_S[lane], 1, 10**6)
    peak, looked = 0, 0.0
    while clock() - started < limit:
        with contextlib.suppress(subprocess.TimeoutExpired):
            return child.wait(timeout=POLL_S), peak
        early = clock() - started < PEAK_EARLY_S
        if clock() - looked >= (min(PEAK_EVERY_S, 1.0) if early else PEAK_EVERY_S):
            looked = clock()
            peak = max(peak, tree_memory_mb(child.pid))
            if most is not None and peak > most:
                break
        if watch:
            try:  # practice: it must never cost a job
                watch()
            except Exception as e:  # noqa: BLE001
                _say(f"the look for an idle job failed: {type(e).__name__}")
                watch = None
    if (rc := child.poll()) is not None:  # it ended by itself just as its time ran out
        return rc, peak
    if most is not None:
        what = f"it holds {peak} MB (at most {most})" if peak > most else f"it ran {limit} s"
        _say(f"stopped: {what}: {SHORT_TOLD}")
    else:
        _say(
            f"stopped: ran longer than the {lane} limit of {limit} s (AGENT_JOBS_{lane.upper()}_LIMIT_S)"
        )
    for sig in (signal.SIGTERM, signal.SIGKILL):
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(child.pid, sig)
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=KILL_GRACE_S)
            break
    return TIMED_OUT, peak


_WORD = re.compile(r"[\w.:-]{1,60}")
_UV_VALUE = ("--directory", "--with", "--python", "-p", "--project", "--env-file", "--group", "--extra")  # fmt: skip
_UV_ALONE = ("--frozen", "--locked", "--no-sync", "--no-dev", "--all-extras", "--all-groups", "--isolated", "--offline", "--no-project", "-q", "--quiet")  # fmt: skip


def kind_of(command: list[str]) -> str:
    """What sort of job this is, for "how much did it use last time": the program, and the module, script or target that names
    it. Never the value of an argument."""
    words = list(command)
    while words:
        head = os.path.basename(words[0])
        if head == "env" or re.fullmatch(r"[A-Za-z_]\w*=.*", words[0], re.S):
            words = words[1:]
        elif head == "nice":
            words = words[3:] if words[1:2] == ["-n"] else words[1:]
        elif head == "uv" and words[1:2] == ["run"]:
            words = words[2:]
            while words and words[0].startswith("-"):
                if words[0] in _UV_VALUE:
                    words = words[2:]
                elif words[0] in _UV_ALONE or "=" in words[0]:
                    words = words[1:]
                else:  # an option not known here: what follows it may be its value
                    return "uv run"
        else:
            break
    if not words:
        return "?"
    program, rest = os.path.basename(words[0]), words[1:]
    shell, python = program in ("sh", "bash", "zsh"), program.startswith("python")
    if python and rest[:1] == ["-m"] and rest[1:]:
        if rest[1] != "pytest":
            return f"{program} -m {rest[1]}"[:80] if _WORD.fullmatch(rest[1]) else program
        program, rest, python = "pytest", rest[2:], False
    plain = [a for a in rest if not a.startswith("-")]
    if program == "pytest":  # some files or the whole suite: not the same size
        named = any(a.endswith(".py") or "::" in a or a.startswith("tests") for a in plain)
        return "pytest files" if named else "pytest"
    if shell or python:
        # code given on the line (-c, -lc, ...) is never part of the name: only a script file's own name is
        flags = rest[: rest.index(plain[0])] if plain else rest
        if any(f.startswith("-") and not f.startswith("--") and "c" in f for f in flags):
            return f"{program} -c"
        script = next((a for a in plain if a.endswith((".py", ".sh", ".bash", ".zsh"))), "")
        name = os.path.basename(script)
        return f"{program} {name}"[:80] if _WORD.fullmatch(name) else program
    if program in ("make", "npm", "pnpm", "yarn", "cargo", "go", "docker", "just", "swift", "git"):
        # the first argument only: after an option, a word may be that option's value
        if rest and not rest[0].startswith("-") and _WORD.fullmatch(rest[0]):
            return f"{program} {rest[0]}"
    return program[:80]


def _kind_peaks() -> dict[str, list[int]]:
    got = _read(state_dir() / "kind-peaks.json")
    return {k: [x for x in v if isinstance(x, int)] for k, v in got.items() if isinstance(v, list)}


def _remember_peak(kind: str, peak: int) -> None:
    kept = _kind_peaks()
    mine = [*kept.pop(kind, []), peak][-KIND_PEAKS:]
    path = state_dir() / "kind-peaks.json"
    tmp = path.with_suffix(f".{os.getpid()}")
    tmp.write_text(json.dumps(dict([*list(kept.items())[-(KINDS_KEPT - 1) :], (kind, mine)])))
    tmp.replace(path)


def _total_mb() -> int:
    return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024)


def door(command: list[str]) -> dict:
    """What a door that looked at memory would say about this start. Only ever said: nothing acts on it."""
    kind = kind_of(command)
    peaks = _kind_peaks().get(kind) or []
    need = max(peaks) if peaks else None
    free = _total_mb() * free_memory_pct() // 100 or None
    keep = _setting("AGENT_JOBS_RESERVE_MB", 3072, 0, 10**6)
    if free is None:
        said, why = "run", "free memory could not be read"
    elif free < keep + (need or 0):
        said = "wait"
        why = f"{free} MB free; {keep} MB are kept" + (f", it used {need} MB last time" if need else "")  # fmt: skip
    else:
        said = "run"
        why = f"it used {need} MB, {free} MB free" if need else "no record of this kind yet"
    return {"kind": kind, "need_mb": need, "free_mb": free, "said": said, "why": why}


def _door_line(line: dict) -> None:
    path = state_dir() / "door.jsonl"
    with contextlib.suppress(FileNotFoundError):
        if path.stat().st_size > DOOR_BYTES:
            path.replace(path.with_suffix(".jsonl.1"))
    _add_line(path, json.dumps(line))


def run(lane: str, command: list[str], what: str = "", urgent: bool = False, card: str = "", docker: bool = False, short: bool = False) -> int:  # fmt: skip
    session = os.environ.pop(RESULT_SESSION, "")  # first: no path below may hand it to the job
    slot = LANES[lane]
    held = _held()
    lanes = {name.split("-")[0] for name in held}
    if SHORT in lanes:  # a test job like any other for what is started inside it
        lanes.add(HEAVY)
    if slot in lanes:  # nested in a job that has this lane: run in its process group, no queueing
        try:
            os.execvp(command[0], command)
        except OSError as e:
            _say(f"cannot start {command[0]}: {e.strerror}")
            return 127
    if slot == DRILL and lanes & {
        HEAVY,
        "deploy",
    }:  # its slot would be held idle, which is what the drill lane ends
        _say(
            "refused: a drill is not started from inside a test, build or deploy job; run it by itself"
        )
        return 2
    if slot == HEAVY and "deploy" in lanes:
        _say(
            f"refused: a {lane} job inside a deploy job can deadlock the lanes; run it before the deploy"
        )
        return 2
    if slot == HEAVY and (rc := _static_first(command)):
        _leave_result(command, rc, clock(), session)
        return rc
    urgent = urgent or os.environ.get(URGENT) == "1"
    where = _where(command)
    docker = docker or _needs_docker(
        command
    )  # never short: its memory is in Docker's machine, where nobody here sees it
    handin = lane == "test" and not docker and _is_handin(command)
    if (
        lane == "test"
        and not docker
        and not handin
        and (short or _is_short(command, where.get("repo", "")))
    ):
        slot = SHORT
    entry = {
        "who": os.environ.get("AGENT_TEAM_AGENT") or os.environ.get("USER") or "?",
        "urgent": urgent,
        "lane": lane,
        "what": " ".join((what or " ".join(command)).split())[:160],
        "where": os.path.basename(os.getcwd()),
        "since": clock(),
        "pid": os.getpid(),
        "order": ORDER,
        "check": _needs_docker(command),
        "long": slot == HEAVY and _is_long(command, where.get("repo", "")),
        "v": VERSION,
        "card": card,
        **where,
    }
    try:  # it must never cost a job
        ask_left()
    except Exception as e:  # noqa: BLE001
        _say(f"nobody could be asked about what was left running: {type(e).__name__}")
    state_dir().joinpath(f"{slot}.queue").mkdir(exist_ok=True)
    # urgent tickets sort before every ordinary one ("0000..." against a nanosecond clock), and among themselves by time
    ns = int(clock() * 1e9)
    stamp = f"{0:020d}.{ns:020d}" if urgent else f"{ns:020d}"
    ticket = state_dir() / f"{slot}.queue" / f"{stamp}.{os.getpid()}"
    queued_at = entry["since"]
    mine: int | None = None
    dmine: int | None = None
    note = state_dir() / f"{slot}.holder"
    fd, name, child, started = None, slot, None, 0.0
    docker = slot != "deploy" and DOCKER not in held and docker
    # the place for short jobs comes first: only a job that waits, in either line, is offered to another computer
    away = _Away(command, entry, docker) if slot in (HEAVY, SHORT) else None
    dticket, dfd = state_dir() / f"{DOCKER}.queue" / ticket.name, None
    starting, early = False, []  # a stop that lands while the job is being started

    def forward(sig: int, _frame: object) -> None:
        if child is None:
            if starting:  # the process may exist already: stop it as soon as we have it
                early.append(sig)
                return
            raise KeyboardInterrupt
        with contextlib.suppress(ProcessLookupError):
            os.killpg(
                child.pid, sig
            )  # the job's whole process group: nothing is left running behind a stopped job

    old = {s: signal.signal(s, forward) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        waiting: list[Path] = []
        if docker:
            dticket.parent.mkdir(exist_ok=True)
            dmine = _make_ticket(dticket, entry)
        while True:
            if docker:  # its turn first, and only then the lane's queue: nobody there ever stands behind this job
                dfd = _docker_turn(dticket)
            mine = _make_ticket(ticket, entry)
            try:
                fd, name = _wait_turn(slot, ticket, waiting, (lambda: _docker_line()[:1] != [dticket]) if docker else None, away, _handin_beside if handin else None)  # fmt: skip
                break
            except _Outranked:
                ticket.unlink(missing_ok=True)
                os.close(mine)
                if dfd is not None:
                    _end_turn(dfd)
                mine, dfd = None, None
        if away:
            away.end()  # its turn came first
        note = state_dir() / f"{name}.holder"
        if docker:
            dticket.unlink(missing_ok=True)
            held[DOCKER] = os.getpid()
        started = clock()
        order: dict = {}
        try:  # practice, as below: it must never cost a job
            if slot == HEAVY and name != SHORT:  # deploys keep their own slot and order
                order = _said_of_line(slot, waiting, ticket)
        except Exception as e:  # noqa: BLE001
            _say(f"the order by card could not be worked out: {type(e).__name__}")
        ticket.unlink(missing_ok=True)
        entry["since"] = started
        note.write_text(json.dumps(entry))
        if docker:
            _turn_note().write_text(json.dumps(entry))  # with the time it started
        seen = {"at": started, "who": entry["who"], "lane": lane, "pid": os.getpid()}
        kind = ""
        try:  # practice: the door only writes what it would say; it must never cost a job
            said = door(command)
            kind = said["kind"]
            _door_line({**seen, **said, **order})
        except Exception as e:  # noqa: BLE001
            _say(f"the door could not write what it would say: {type(e).__name__}")
        argv = ["/usr/bin/nice", "-n", "10", *command] if slot in NICED else command
        try:
            held[name] = os.getpid()
            env = {**os.environ, HELD: ",".join(f"{s}={p}" for s, p in held.items())}
            env.pop(URGENT, None)  # a nested job queues on its own terms
            if slot in NICED:
                env = cap_env(workers_per_job(), {**env, WORKERS: str(workers_per_job())})
            starting = True
            try:
                child = subprocess.Popen(argv, start_new_session=True, env=env)
            finally:
                starting = False
        except OSError as e:
            _say(f"cannot start {command[0]}: {e.strerror}")
            return 127
        if early:
            forward(early[0], None)
        idle = _Idle(child.pid, slot, note, entry) if slot == HEAVY else None
        limits = SHORT if slot == SHORT else HANDIN if name == SHORT else lane
        rc, peak = _finish(child, limits, started, idle.look if idle else None)  # fmt: skip
        reap_group(child.pid, slot)
        rc = 128 - rc if rc < 0 else rc
        _leave_result(command, rc, started, session)
        _history(entry, queued_at, started, clock(), rc, bool(session or os.environ.get(SESSION)))
        if (
            slot in (HEAVY, SHORT) and not rc
        ):  # a run that failed early says nothing about its length
            _remember_length(command, clock() - started, where.get("repo", ""))
        elif (
            slot == SHORT and rc == TIMED_OUT
        ):  # ended as not short: next time it goes to the test slots
            _remember_length(command, LIMIT_S[SHORT], where.get("repo", ""))
        if peak and slot != SHORT:  # the lane's figure is for the big ones
            with contextlib.suppress(OSError):
                (state_dir() / f"{lane}.peaks").write_text(json.dumps([*_peaks(lane), peak][-20:]))
        if kind:
            with contextlib.suppress(Exception):  # as above
                if peak:
                    _remember_peak("make handin" if handin else kind, peak)
                _door_line({"at": clock(), "pid": os.getpid(), "kind": kind, "peak_mb": peak or None, "rc": rc, "done": True})  # fmt: skip
        return rc
    except _DoneThere as there:
        # dated at the offer: what was edited since is newer than this result
        _leave_result(command, 0, there.offered, session)
        _history(entry, queued_at, clock() - there.ran_s, clock(), 0, bool(session or os.environ.get(SESSION)))  # fmt: skip
        return 0
    except KeyboardInterrupt:
        return 130
    finally:
        if away:
            away.end()
        ticket.unlink(missing_ok=True)
        dticket.unlink(missing_ok=True)
        if dfd is not None:
            _end_turn(dfd)
        for lock in (mine, dmine):
            if lock is not None:
                os.close(lock)
        if fd is not None:
            note.unlink(missing_ok=True)
            os.close(fd)
            _remember(SHORT if name == SHORT else slot, clock() - started)
        for s, h in old.items():
            signal.signal(s, h)


def status() -> dict:
    out = {}
    for pool in POOLS:
        running = _running(pool)
        slots = len(slot_names(pool))
        seen = sorted(_durations(pool))
        typical = seen[len(seen) // 2] if seen else None
        on_hold = pool in NICED and (
            memory_pressure() >= 2 or bool(low_disk())
        )  # no honest estimate behind a hold
        queued = []
        for i, ticket in enumerate(
            _queue(pool), 1
        ):  # rough: whole rounds of a typical job over the usable slots
            eta = (
                None
                if typical is None or on_hold
                else round(typical * (1 + (i - 1) // max(1, slots)))
            )
            queued.append({**_read(ticket), "position": i, "eta_s": eta})
        cpu = job_cpu([int(h["pid"]) for h in running if isinstance(h.get("pid"), int)])
        running = [{**h, "cpu_pct": cpu[h["pid"]]} if h.get("pid") in cpu else h for h in running]
        out[pool] = {
            "running": running[0] if running else None,
            "slots": running,
            "of": slots,
            "queued": queued,
            "peak_mb": {
                lane: max(p) for lane, slot in LANES.items() if slot == pool and (p := _peaks(lane))
            },
        }
    turn = holder(DOCKER)
    waiting = [{**_read(t), "position": i} for i, t in enumerate(_docker_line(), 1)]
    out[DOCKER] = {
        "holder": turn or None,
        "queued": [e for e in waiting if e.get("pid") != turn.get("pid")],
    }
    out["memory_pressure"] = memory_pressure()
    out["memory_free_pct"] = free_memory_pct()
    out["disk_free_gb"] = None if (free := free_disk_gb()) is None else round(free, 1)
    out["disk_hold"] = low_disk()
    return out


def _tree_of(cwd: str) -> str | None:
    done = subprocess.run(
        ["git", "-C", cwd, "rev-parse", "--verify", "HEAD^{tree}"],
        capture_output=True,
        text=True,
        check=False,
    )
    tree = done.stdout.strip()
    return tree if done.returncode == 0 and len(tree) in (40, 64) else None


def _clean(cwd: str) -> bool:
    """Nothing modified or untracked (ignored files do not count): the checkout is exactly what HEAD says."""
    done = subprocess.run(
        ["git", "-C", cwd, "status", "--porcelain"], capture_output=True, text=True, check=False
    )
    return done.returncode == 0 and not done.stdout.strip()


def green_dir() -> Path:
    d = state_dir() / "green"
    d.mkdir(exist_ok=True)
    return d


def record_pass(cwd: str) -> tuple[int, str]:
    if (os.environ.get("PYTEST_ADDOPTS") or "").strip():
        return (
            4,
            "PYTEST_ADDOPTS is set (a narrowed run, e.g. -k or --lf, is not a full check): not recorded",
        )
    tree = _tree_of(cwd)
    if tree is None:
        return 2, "not a git checkout: nothing recorded"
    if not _clean(cwd):
        return (
            3,
            "uncommitted or untracked changes: not recorded (the tested tree is not the committed one)",
        )
    entry = {
        "tree": tree,
        "at": time.time(),
        "who": os.environ.get("AGENT_TEAM_AGENT") or os.environ.get("USER") or "?",
        "where": os.path.basename(os.path.abspath(cwd)),
    }
    green_dir().joinpath(tree).write_text(json.dumps(entry))
    old = sorted(green_dir().iterdir(), key=lambda p: p.stat().st_mtime)[
        :-200
    ]  # the last 200 trees are enough
    for p in old:
        p.unlink(missing_ok=True)
    return 0, f"recorded: tree {tree[:12]} passed a full check"


def passed(tree: str) -> dict | None:
    if not tree.isalnum() or len(tree) not in (40, 64):
        return None
    got = _read(green_dir() / tree)
    return got or None


def main(argv: list[str]) -> int:
    if argv[:1] == ["pass"]:
        if argv[1:2] == ["record"]:
            rc, text = record_pass(os.getcwd())
            print(text)
            return rc
        if argv[1:2] == ["check"] and len(argv) == 3:
            got = passed(argv[2])
            print(json.dumps(got) if got else "no recorded pass for that tree")
            return 0 if got else 1
        print(USAGE, file=sys.stderr)
        return 2
    if argv[:1] == ["ask"] and argv[1:] in ([], ["on"], ["off"]):
        switch = state_dir() / ASK_FILE
        if argv[1:] == ["on"]:
            switch.touch()
        elif argv[1:] == ["off"]:
            switch.unlink(missing_ok=True)
        print(
            f"asking the owner of an idle job, and about memory and leftovers: {'on' if switch.exists() else 'off'}"
        )
        return 0
    if argv[:1] == ["away"] and (argv[1:] in ([], ["off"]) or (
        len(argv) == 3 and argv[1] in ("practice", "on") and MACHINE.fullmatch(argv[2])
    )):  # fmt: skip
        if argv[1:]:
            _Away._write(state_dir() / AWAY_FILE, {"mode": argv[1], "machine": "".join(argv[2:])})
        print(away_said())
        return 0
    if argv[:1] == ["stays"] and len(argv) == 3:
        rc, text = mark_stays(argv[1], argv[2])
        print(text)
        return rc
    if argv[:1] == ["release"]:
        if argv[1:] == ["--off"] or (
            len(argv) == 3 and argv[1] == "--card" and CARD_ID.fullmatch(argv[2])
        ):
            rc, text = mark_release(argv[2] if len(argv) == 3 else "")
            print(text)
            return rc
        print(USAGE, file=sys.stderr)
        return 2
    if argv[:1] == ["status"]:
        s = status()
        if "--json" in argv:
            print(json.dumps(s))
            return 0
        for pool, name in (
            (HEAVY, "test/build"),
            (SHORT, "short"),
            (DRILL, "drill"),
            ("deploy", "deploy"),
        ):
            if (lane := s.get(pool)) is None:
                continue
            print(
                f"{name}: {len(lane['slots'])}/{lane['of']} slots in use"
                if lane["slots"]
                else f"{name}: free"
            )
            for e in lane["slots"]:
                cpu = f" [{e['cpu_pct']}% CPU]" if "cpu_pct" in e else ""
                if "idle_since" in e and lane["queued"]:
                    asks = "asks" if (state_dir() / ASK_FILE).exists() else "would ask"
                    cpu += f" - idle {round((clock() - e['idle_since']) / 60)} min while others wait: {asks} {e.get('who', '?')}"
                print(f"  running {_label(e)}{cpu}")
            if lane["peak_mb"]:
                print(
                    "  peak memory, last 20 jobs: "
                    + ", ".join(f"{k} {v} MB" for k, v in lane["peak_mb"].items())
                )
            for e in lane["queued"]:
                eta = f", starts in about {e['eta_s']}s" if e["eta_s"] is not None else ""
                if e.get("why"):
                    eta = f" - {e['why']}" + (
                        eta if not str(e["why"]).startswith("holding") else ""
                    )
                print(f"  {e['position']}. waiting {_label(e)}{eta}")
        turn = s.get(DOCKER) or {}
        if got := turn.get("holder"):
            print(f"docker: in use by {_label(got)}")
        for e in turn.get("queued") or []:
            print(f"  waiting {_label(e)}" + (f" - {e['why']}" if e.get("why") else ""))
        level = s["memory_pressure"]
        word = "critical" if level >= 4 else "warn" if level >= 2 else "normal"
        print(f"memory: {word}, {s['memory_free_pct']}% free")
        if s["disk_hold"]:
            print(f"disk: {s['disk_hold']}")
        elif s["disk_free_gb"] is not None:
            print(f"disk: {s['disk_free_gb']} GB free")
        return 0
    if len(argv) >= 1 and argv[0] in LANES:
        lane, rest, what, urgent, card, docker = argv[0], argv[1:], "", False, "", False
        short = False
        while rest[:1] in (["--what"], ["--urgent"], ["--card"], ["--docker"], ["--short"]):
            if rest[0] == "--urgent":
                urgent, rest = True, rest[1:]
            elif rest[0] == "--short":
                short, rest = True, rest[1:]
            elif rest[0] == "--docker":
                docker, rest = True, rest[1:]
            elif len(rest) < 2:
                break
            elif rest[0] == "--what":
                what, rest = rest[1], rest[2:]
            else:
                if CARD_ID.fullmatch(rest[1]):
                    card = rest[1]
                else:
                    _say("--card is not a card id: the branch's card counts")
                rest = rest[2:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if rest:
            return run(lane, rest, what, urgent, card, docker, short)
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
