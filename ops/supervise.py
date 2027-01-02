"""Run a service command in its own process group and leave nothing of it behind.

`ops run <service>` execs this (`python -I -S ops/supervise.py [--guard] [--name S --run-dir D --takeover M --good F] -- cmd...`, standard library
only, so it stays small). The services are `uv run` chains: when launchd stopped a job whose service did not exit, it killed the
top `uv` only and the inner uv and uvicorn lived on with parent 1 (BRAIN-MCP-ORPHANS). On SIGTERM/SIGINT/SIGHUP, or when our
parent dies, the whole group gets SIGTERM, and SIGKILL after GRACE_S (below launchd's exit timeout of 5 s, as `launchctl print`
shows it for these jobs, so we act before launchd does).

ONE-HUB: nothing of that happens when THIS process is killed alone, and the service lives on, holding its port and database. So
the group it starts is written to `<run-dir>/<service>.json`, and the next start looks: is a process of a recorded group still
there (same boot, and not a stranger with the same number)? `--takeover on` ends it first, `practice` only writes that it would,
`off` does neither. The file keeps EVERY group that still has a live process: a failed start must not make the next one forget
the old service. A group that ends while we watch is taken out again, so only a wrapper killed alone leaves one: a number that
is left behind comes round again, and then names a stranger. `--members <file>` prints those process ids (launchd_reload's
reap uses it)."""

from __future__ import annotations

import calendar
import contextlib
import json
import os
import signal
import subprocess
import sys
import time

GRACE_S = 4.0
KILL_S = 5.0  # after SIGKILL: how long a group may still be there before we give up
STUCK_S = 60.0  # then the wait before the exit that lets launchd try again
STUCK = 75
HEALTHY_S = 60.0  # a service still up after this long started on good settings (--good)
POLL_S = 0.1
ABOUT_S = 5.0
STARTS_KEPT = 50
FLAP_STARTS, FLAP_S = 3, 1800  # so many starts nobody asked for within half an hour: it flaps
KEEPER_MARK_S = 300  # the keeper's note that it acts counts for the start that follows within this


def _signal_group(pgid: int, sig: int) -> bool:
    """False when the group has no process left that can be signalled."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):  # macOS: EPERM for a group of zombies only
        return False
    return True


# ------------------------------------------------------------------------------------------------- the record of groups


def boot_session() -> str:
    """Changes with every restart of the machine; "" when it cannot be read."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        if os.path.exists("/proc/sys/kernel/random/boot_id"):
            with open("/proc/sys/kernel/random/boot_id") as f:
                return f.read().strip()
        out = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            timeout=10,
        )  # noqa: S603
        return out.stdout.strip()
    return ""


def processes() -> dict[int, tuple[int, float]]:
    """{pid: (process group, start in epoch seconds)} of every process that is not a zombie; {} when `ps` fails, which means
    "cannot tell", never "nobody is there"."""
    try:
        out = subprocess.run(  # noqa: S603
            ["/bin/ps", "-axo", "pid=,pgid=,stat=,lstart="], capture_output=True, text=True, timeout=10,
            env={"LC_ALL": "C", "TZ": "UTC0"},
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return {}
    found = {}
    for line in out.stdout.splitlines():
        part = line.split(None, 3)
        with contextlib.suppress(ValueError, IndexError):
            if not part[2].startswith("Z"):
                at = time.strptime(
                    " ".join(part[3].split()), "%a %b %d %H:%M:%S %Y"
                )  # UTC: asked for above
                found[int(part[0])] = (int(part[1]), float(calendar.timegm(at)))
    return found


def read_record(path: str) -> dict:
    try:
        with open(path) as f:
            got = json.load(f)
        return got if isinstance(got, dict) and isinstance(got.get("groups"), list) else {}
    except (OSError, ValueError):
        return {}


def members(group: dict, table: dict[int, tuple[int, float]]) -> list[int]:
    """The live processes that are this recorded group, and none when the number is a stranger's by now."""
    try:
        pgid, start = int(group["pgid"]), float(group["start"])
    except (KeyError, TypeError, ValueError):
        return []
    if pgid <= 1 or pgid == os.getpgrp():
        return []
    slack = (
        ABOUT_S if group.get("about") else 0.0
    )  # noted by the clock, when `ps` gave no start time
    leader = table.get(pgid)
    if (
        leader and abs(leader[1] - start) > slack
    ):  # the number was given out again, so the recorded group is gone
        return []
    return [
        pid
        for pid, (group_of, at) in table.items()
        if group_of == pgid and at >= start - slack and pid != os.getpid()
    ]


def left_over(
    record: dict, table: dict[int, tuple[int, float]] | None = None, boot: str | None = None
) -> list[dict]:
    """The recorded groups that still have a live process, from this boot only. All of them when that cannot be told (`ps` or
    the boot number cannot be read): a busy machine must not make us forget a service."""
    if not record:
        return []
    boot = boot_session() if boot is None else boot
    if boot and record.get("boot") != boot:
        return []
    table = processes() if table is None else table
    if not boot or not table:
        return list(record["groups"])
    return [g for g in record["groups"] if members(g, table)]


def write_record(path: str, groups: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(
            {
                "boot": boot_session() or read_record(path).get("boot", ""),
                "at": _now(),
                "groups": groups,
            },
            f,
        )
    os.replace(tmp, path)


def forget(path: str, pgid: int) -> None:
    """The group is over: out of the record, with every other group that has nobody left."""
    record = read_record(path)
    if record:
        with contextlib.suppress(OSError):
            write_record(path, [g for g in left_over(record) if g.get("pgid") != pgid])


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def incident(run_dir: str, name: str, did: str, held: bool | None) -> None:
    """One line for whoever reads what was repaired (a fixed sentence, never a program's output). It never stops a start."""
    with contextlib.suppress(Exception):
        try:
            from ops import incidents
        except (
            ImportError
        ):  # run as a program (`python3 -I ops/supervise.py`), or from the keeper's own copy
            sys.path.append(os.path.dirname(os.path.abspath(__file__)))
            import incidents
        what = f"an older copy of {name} was still running at a new start"
        incidents.add(run_dir, f"{name}:left-over", what, did, held, "supervise")


def end_groups(groups: list[dict], grace: float, asked: list[int]) -> list[dict]:
    """SIGTERM, after `grace` SIGKILL, at most KILL_S more. Returns the groups that are still there."""
    for sig, limit in ((signal.SIGTERM, grace), (signal.SIGKILL, KILL_S)):
        if table := processes():  # looked again right before a signal; without a look, no signal
            groups = [g for g in groups if members(g, table)]
            for g in groups:
                _signal_group(int(g["pgid"]), sig)
        end = time.monotonic() + limit
        while groups and time.monotonic() < end and not asked:
            time.sleep(POLL_S)
            if table := processes():
                groups = [g for g in groups if members(g, table)]
    return groups


def clear_the_way(
    name: str, run_dir: str, takeover: str, grace: float, asked: list[int]
) -> list[dict] | None:
    """Before a start. Returns the recorded groups that are still there, or None when they had to go and would not."""
    table = processes()
    old = left_over(read_record(os.path.join(run_dir, f"{name}.json")), table)
    if (
        not old or takeover == "off" or not table
    ):  # without a look nothing is ended; the database lock keeps the start safe
        return old
    if takeover != "on":
        if new := [
            g for g in old if not g.get("said")
        ]:  # one line per group, not one at every failed start
            print(
                f"supervise: would end an older {name} that is still running (HUB_TAKEOVER=practice)",
                file=sys.stderr,
                flush=True,
            )
            incident(run_dir, name, "would end it before the start", None)
            for g in new:
                g["said"] = True
        return old
    print(f"supervise: ending an older {name} that is still running", file=sys.stderr, flush=True)
    stuck = end_groups(old, grace, asked)
    incident(run_dir, name, "could not end it" if stuck else "ended it before the start", not stuck)
    return None if stuck else []


# ------------------------------------------------------------------------------------------- the starts of a service


def _starts_file(run_dir: str, name: str) -> str:
    return os.path.join(run_dir, f"{name}.starts")


def starts(run_dir: str, name: str) -> list[dict]:
    """[{at, planned}] of the last starts, oldest first."""
    try:
        with open(_starts_file(run_dir, name)) as f:
            got = json.load(f)
    except (OSError, ValueError):
        return []
    rows = got if isinstance(got, list) else []
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("at"), (int, float))]


def flapping(run_dir: str, name: str, now: float | None = None, keepers: bool = True) -> int:
    """How many starts nobody asked for in the last half hour, when that is FLAP_STARTS or more; else 0. `keepers`: count the
    starts the keeper's own repairs caused too."""
    now = time.time() if now is None else now
    n = sum(
        0 <= now - r["at"] < FLAP_S
        and not r.get("planned")
        and (keepers or r.get("by") != "keeper")
        for r in starts(run_dir, name)
    )
    return n if n >= FLAP_STARTS else 0


def _mark(run_dir: str, name: str) -> str:
    return os.path.join(run_dir, f"{name}.repair")


def mark_repair(run_dir: str, name: str) -> None:
    """The keeper, before it restarts or loads a service: the start that follows is its own doing."""
    with contextlib.suppress(OSError):
        with open(os.open(_mark(run_dir, name), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w"):
            pass
        os.utime(_mark(run_dir, name))


def _take_mark(run_dir: str, name: str) -> bool:
    try:
        fresh = time.time() - os.stat(_mark(run_dir, name)).st_mtime < KEEPER_MARK_S
        os.unlink(_mark(run_dir, name))
    except OSError:
        return False
    return fresh


def planned_start(run_dir: str, name: str) -> bool:
    """Did somebody ask for this start: a deploy or `prod.sh restart` at work, or the off-note a reload writes around it."""
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import hold
    import offnote

    data = os.path.dirname(os.path.abspath(run_dir))
    if offnote.counts(offnote.read(f"com.agent-infra.{name}")) or hold.deploying(data, 60):
        return True
    try:
        return time.time() - os.stat(os.path.join(data, "restart.lock")).st_mtime < 600
    except OSError:
        return False


def note_start(run_dir: str, name: str) -> None:
    """One line for this start. Never raises: whatever is wrong here, the service starts."""
    with contextlib.suppress(Exception):
        planned = False
        with contextlib.suppress(Exception):
            planned = planned_start(run_dir, name)
        row = {"at": time.time(), "planned": planned}
        if _take_mark(run_dir, name):
            row["by"] = "keeper"
        rows = [*starts(run_dir, name), row][-STARTS_KEPT:]
        os.makedirs(run_dir, mode=0o700, exist_ok=True)
        tmp = f"{_starts_file(run_dir, name)}.{os.getpid()}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(rows, f)
        os.replace(tmp, _starts_file(run_dir, name))


# ------------------------------------------------------------------------------------------------------------ the run


def run(
    cmd: list[str],
    grace: float = GRACE_S,
    name: str = "",
    run_dir: str = "",
    takeover: str = "off",
    good: str = "",
    healthy: float = HEALTHY_S,
    parent: int = 0,
) -> int:
    asked: list[int] = []
    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, lambda n, _f: asked.append(n))
    # under a guard: its pid, taken before the fork, so a guard already gone is seen
    parent = parent or os.getppid()
    older: list[dict] = []
    if name and run_dir:
        found = clear_the_way(name, run_dir, takeover, grace, asked)
        if found is None:
            end = time.monotonic() + STUCK_S
            while time.monotonic() < end and not asked:
                time.sleep(POLL_S)
            return STUCK
        older = found
        if asked:
            return 0
        note_start(run_dir, name)
    child = subprocess.Popen(cmd, start_new_session=True)  # noqa: S603 (our own fixed argv)
    record = os.path.join(run_dir, f"{name}.json") if name and run_dir else ""
    if record:
        got = processes().get(child.pid)
        group = (
            {"pgid": child.pid, "start": got[1]}
            if got
            else {"pgid": child.pid, "start": int(time.time()), "about": True}
        )
        with contextlib.suppress(OSError):  # a full disk must not stop the service
            write_record(record, [*older, group])
    deadline: float | None = None

    def stop() -> float:
        _signal_group(child.pid, signal.SIGTERM)
        return time.monotonic() + grace

    healthy_at = time.monotonic() + healthy
    while child.poll() is None:
        if good and deadline is None and time.monotonic() >= healthy_at:
            with contextlib.suppress(OSError):  # the settings this start read become the good copy
                os.replace(good, os.path.join(os.path.dirname(good), "prod.env.good"))
            good = ""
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
    if record:
        forget(record, child.pid)
    rc = child.returncode
    if asked and rc == -signal.SIGTERM:
        return 0  # we asked it to stop and it did
    return rc if rc >= 0 else 128 - rc


def guard() -> int:
    """--guard (START-CHAIN I9): split in two. The process launchd holds only passes signals on and waits; the work goes on in its
    child. With no `uv` above us, a kill of that one process would otherwise take the supervisor and leave the service running,
    holding its port and database: now the child sees its parent go, as it did under `uv run`. Returns in the child only, with
    the guard's pid."""
    child = 0
    early: list[int] = []

    def on(n: int, _f: object) -> None:
        if not child:
            early.append(n)
        else:
            with contextlib.suppress(OSError):
                os.kill(child, n)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, on)
    me = os.getpid()
    child = os.fork()
    if not child:
        if early:
            sys.exit(0)  # asked to stop before anything was started
        return me
    for n in early:
        on(n, None)
    status = os.waitpid(child, 0)[1]
    code = os.waitstatus_to_exitcode(status)
    os._exit(code if code >= 0 else 128 - code)


def main(argv: list[str]) -> int:
    if argv[:1] == ["--members"] and len(argv) == 2:
        table = processes()
        for g in left_over(read_record(argv[1]), table):
            for pid in members(g, table):
                print(pid)
        return 0
    parent = 0
    if argv[:1] == ["--guard"]:
        argv = argv[1:]
        parent = guard()
    options = {"--name": "", "--run-dir": "", "--takeover": "off", "--good": ""}
    while len(argv) >= 2 and argv[0] in options:
        options[argv[0]], argv = argv[1], argv[2:]
    if argv[:1] == ["--"]:
        argv = argv[1:]
    return run(
        argv,
        name=options["--name"],
        run_dir=options["--run-dir"],
        takeover=options["--takeover"],
        good=options["--good"],
        parent=parent,
    )


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        sys.exit(main(sys.argv[1:]))
