#!/usr/bin/env python3
"""agent-job: heavy work on one host, in lanes, so no agent waits behind someone else's long job for nothing (TASK-214).

    agent-job test|build|deploy [--urgent] [--what TEXT] -- <command...>
    agent-job status [--json]
    agent-job pass record | pass check <tree>

Lanes: `test` and `build` share a small pool of slots per host (niced). The first slot is always usable; extra ones
($AGENT_JOBS_TEST_SLOTS, default 2 in all) are given out only while at least $AGENT_JOBS_MIN_FREE_PCT (default 50) percent of memory is
free. Nothing starts while the OS reports memory pressure. `deploy` has its own slot, so a short deploy never queues behind a test suite,
and two deploys never overlap. One queue per lane, first come, first served. A slot is an flock, so a holder that dies frees it by
itself; waiting tickets of dead processes are dropped.

Urgent: `--urgent` (or AGENT_JOBS_URGENT=1) puts the job at the front of its lane's queue, behind only other urgent jobs; for a card the
owner marked urgent, or one the lead flags. A job already running is never stopped for it.

CPU: a heavy job is told how many worker processes it may run, in AGENT_JOBS_WORKERS: the core budget (AGENT_JOBS_CORE_BUDGET, default 10 of
the host's 12 cores, so two always stay idle) divided by the slots of the lane, so all concurrent test runs together stay inside it.

Green trees: `pass record` (in a clean checkout, after a full check passed) remembers the git tree hash of HEAD; `pass check <tree>` says
whether that exact tree already passed one, so the same tree is not tested again (ship uses it). Tests of a tree are only as good as the
tree is exact: a dirty checkout is never recorded.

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
import shlex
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
    "`agent-job status` shows who is running what, your place in the queue and a rough wait."
)
LANES = {"test": "heavy", "build": "heavy", "deploy": "deploy"}  # lane -> slot
HEAVY = "heavy"
HELD = "AGENT_JOBS_HELD"  # "slot=holderpid,..." of the lanes the surrounding job tree holds
# a caller that hides its session from the command (foundry's ship) names it here for the result record; the job never sees it
RESULT_SESSION = "AGENT_JOBS_SESSION"
URGENT = "AGENT_JOBS_URGENT"
WORKERS = "AGENT_JOBS_WORKERS"  # worker processes this heavy job may use (pytest -n)
POLL_S = 0.5
SAY_EVERY_S = 30.0
USAGE = "usage: agent-job test|build|deploy [--urgent] [--what TEXT] -- <command...>  |  agent-job status [--json]  |  agent-job pass record|check <tree>"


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


def free_memory_pct() -> int:
    """Percent of memory free; 0 when it cannot be read (never open an extra slot on a guess)."""
    fake = os.environ.get("AGENT_JOBS_FREE_FILE")  # tests: a file holding the percentage
    try:
        if fake:
            return int(Path(fake).read_text().strip() or 0)
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            kb = {
                k: int(v.split()[0])
                for k, _, v in (x.partition(":") for x in meminfo.read_text().splitlines())
                if v.split()
            }
            return kb["MemAvailable"] * 100 // kb["MemTotal"]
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
    return max(1, _setting("AGENT_JOBS_CORE_BUDGET", 10, 1, 64) // len(slot_names(pool)))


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
        if (
            slot.split("-")[0] in LANES.values()
            and pid.isdigit()
            and holder(slot).get("pid") == int(pid)
        ):
            out[slot] = int(pid)
    return out


def _label(entry: dict) -> str:
    since = int(time.time() - float(entry.get("since") or time.time()))
    urgent = "[urgent] " if entry.get("urgent") else ""
    return f"{entry.get('who', '?')}: {urgent}{entry.get('what', '?')} ({since}s)"


def _say(text: str) -> None:
    print(f"agent-job: {text}", file=sys.stderr, flush=True)


def _wait_turn(pool: str, ticket: Path) -> tuple[int, str]:
    """Block until this ticket is the oldest, the machine has room (heavy lane) and a slot is ours; returns (lock fd, slot name)."""
    said, last = "", 0.0
    names = slot_names(pool)
    while True:
        queue = _queue(pool)
        why = ""
        if not queue or queue[0] != ticket:
            why = f"waiting: {len([p for p in queue if p < ticket])} ahead" + _running_text(pool)
        elif pool == HEAVY and (level := memory_pressure()) >= 2:
            why = f"holding: memory pressure is {'critical' if level >= 4 else 'warn'}"
        else:
            for i, name in enumerate(names):
                if i and free_memory_pct() < _setting("AGENT_JOBS_MIN_FREE_PCT", 50, 1, 99):
                    break
                fd = _try_lock(name)
                if fd is not None:
                    return fd, name
            why = "waiting: no free slot" + _running_text(pool)
        key = why.split(";")[0].split("(")[0]
        if key != said or time.monotonic() - last >= SAY_EVERY_S:
            said, last = key, time.monotonic()
            _say(why)
        time.sleep(POLL_S)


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


def _history(entry: dict, queued: float, started: float, ended: float, rc: int) -> None:
    """HUB-WAIT-METRICS: one line per finished job in $STATE/waits.jsonl: who queued when, started when, ended when. The hub reads it
    (this host only) to tell time spent waiting in the queue from time spent working. Nothing about the command beyond its lane."""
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
                    }
                )
                + "\n"
            )
    except Exception:  # noqa: BLE001  a history line must never fail a job
        pass


def _leave_result(command: list[str], rc: int, started: float, session: str = "") -> None:
    """EVIDENCE-GATES: inside Claude Code, the job's true exit is left for that session's hook to report (a background run has no
    exit code the hook can see). On this machine only, readable by this user only; nothing is sent from here. A result that
    cannot be left is said, never swallowed."""
    sid = session or os.environ.get("CLAUDE_CODE_SESSION_ID", "")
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
    left = [(pid, cmd) for pid, cmd in _group_left(pgid) if slot == HEAVY or "--headless" in cmd]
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


def run(lane: str, command: list[str], what: str = "", urgent: bool = False) -> int:
    session = os.environ.pop(RESULT_SESSION, "")  # first: no path below may hand it to the job
    slot = LANES[lane]
    held = _held()
    lanes = {name.split("-")[0] for name in held}
    if slot in lanes:  # nested in a job that has this lane: run in its process group, no queueing
        try:
            os.execvp(command[0], command)
        except OSError as e:
            _say(f"cannot start {command[0]}: {e.strerror}")
            return 127
    if slot == HEAVY and "deploy" in lanes:
        _say(
            f"refused: a {lane} job inside a deploy job can deadlock the lanes; run it before the deploy"
        )
        return 2
    urgent = urgent or os.environ.get(URGENT) == "1"
    entry = {
        "who": os.environ.get("AGENT_TEAM_AGENT") or os.environ.get("USER") or "?",
        "urgent": urgent,
        "lane": lane,
        "what": " ".join((what or " ".join(command)).split())[:160],
        "where": os.path.basename(os.getcwd()),
        "since": time.time(),
        "pid": os.getpid(),
    }
    state_dir().joinpath(f"{slot}.queue").mkdir(exist_ok=True)
    # urgent tickets sort before every ordinary one ("0000..." against a nanosecond clock), and among themselves by time
    stamp = f"{0:020d}.{time.time_ns():020d}" if urgent else f"{time.time_ns():020d}"
    ticket = state_dir() / f"{slot}.queue" / f"{stamp}.{os.getpid()}"
    queued_at = entry["since"]
    ticket.write_text(json.dumps(entry))
    note = state_dir() / f"{slot}.holder"
    fd, child, started = None, None, 0.0

    def forward(sig: int, _frame: object) -> None:
        if child is None:
            raise KeyboardInterrupt
        with contextlib.suppress(ProcessLookupError):
            os.killpg(
                child.pid, sig
            )  # the job's whole process group: nothing is left running behind a stopped job

    old = {s: signal.signal(s, forward) for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)}
    try:
        fd, name = _wait_turn(slot, ticket)
        note = state_dir() / f"{name}.holder"
        started = time.time()
        ticket.unlink(missing_ok=True)
        entry["since"] = time.time()
        note.write_text(json.dumps(entry))
        argv = ["/usr/bin/nice", "-n", "10", *command] if slot == HEAVY else command
        try:
            held[name] = os.getpid()
            env = {**os.environ, HELD: ",".join(f"{s}={p}" for s, p in held.items())}
            env.pop(URGENT, None)  # a nested job queues on its own terms
            if slot == HEAVY:
                env = cap_env(workers_per_job(), {**env, WORKERS: str(workers_per_job())})
            child = subprocess.Popen(argv, start_new_session=True, env=env)
        except OSError as e:
            _say(f"cannot start {command[0]}: {e.strerror}")
            return 127
        rc = child.wait()
        reap_group(child.pid, slot)
        rc = 128 - rc if rc < 0 else rc
        _leave_result(command, rc, started, session)
        _history(entry, queued_at, started, time.time(), rc)
        return rc
    except KeyboardInterrupt:
        return 130
    finally:
        ticket.unlink(missing_ok=True)
        if fd is not None:
            note.unlink(missing_ok=True)
            os.close(fd)
            _remember(slot, time.time() - started)
        for s, h in old.items():
            signal.signal(s, h)


def status() -> dict:
    out = {}
    for pool in sorted(set(LANES.values())):
        running = _running(pool)
        slots = len(slot_names(pool))
        seen = sorted(_durations(pool))
        typical = seen[len(seen) // 2] if seen else None
        queued = []
        for i, ticket in enumerate(
            _queue(pool), 1
        ):  # rough: whole rounds of a typical job over the usable slots
            eta = None if typical is None else round(typical * (1 + (i - 1) // max(1, slots)))
            queued.append({**_read(ticket), "position": i, "eta_s": eta})
        cpu = job_cpu([int(h["pid"]) for h in running if isinstance(h.get("pid"), int)])
        running = [{**h, "cpu_pct": cpu[h["pid"]]} if h.get("pid") in cpu else h for h in running]
        out[pool] = {
            "running": running[0] if running else None,
            "slots": running,
            "of": slots,
            "queued": queued,
        }
    out["memory_pressure"] = memory_pressure()
    out["memory_free_pct"] = free_memory_pct()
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
    if argv[:1] == ["status"]:
        s = status()
        if "--json" in argv:
            print(json.dumps(s))
            return 0
        for pool, name in ((HEAVY, "test/build"), ("deploy", "deploy")):
            lane = s[pool]
            print(
                f"{name}: {len(lane['slots'])}/{lane['of']} slots in use"
                if lane["slots"]
                else f"{name}: free"
            )
            for e in lane["slots"]:
                cpu = f" [{e['cpu_pct']}% CPU]" if "cpu_pct" in e else ""
                print(f"  running {_label(e)}{cpu}")
            for e in lane["queued"]:
                eta = f", starts in about {e['eta_s']}s" if e["eta_s"] is not None else ""
                print(f"  {e['position']}. waiting {_label(e)}{eta}")
        level = s["memory_pressure"]
        word = "critical" if level >= 4 else "warn" if level >= 2 else "normal"
        print(f"memory: {word}, {s['memory_free_pct']}% free")
        return 0
    if len(argv) >= 1 and argv[0] in LANES:
        lane, rest, what, urgent = argv[0], argv[1:], "", False
        while rest[:1] in (["--what"], ["--urgent"]):
            if rest[0] == "--urgent":
                urgent, rest = True, rest[1:]
            elif len(rest) >= 2:
                what, rest = rest[1], rest[2:]
            else:
                break
        if rest[:1] == ["--"]:
            rest = rest[1:]
        if rest:
            return run(lane, rest, what, urgent)
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
