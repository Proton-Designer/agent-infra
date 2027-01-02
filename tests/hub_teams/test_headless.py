"""HEADLESS-ORPHAN: an orphaned headless browser on a temp profile is reaped (never Ayman's browser), and a finished agent-job
takes what it left in its process group with it."""

from __future__ import annotations

import dataclasses
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hub_teams import guard, jobs
from tests.hub_teams.fakes import bare_supervisor

JOBS = Path(jobs.__file__)
EDGE = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
SCRATCH = "/private/tmp/claude-501/-Users-x-dev-ulm/abc/scratchpad/edge15e/profile-e"


T0 = 1000.0


@pytest.fixture(autouse=True)
def _ten_minute_window(monkeypatch):
    """The tests drive a 600 s window (the mechanism); production waits three hours (test_the_production_window_is_three_hours)."""
    monkeypatch.setattr(guard, "HEADLESS_IDLE_S", 600.0)


def edge(args: str = "", profile: str = SCRATCH, port: int | None = 9455) -> str:
    flags = [] if "nohead" in args else ["--headless=new"]
    if port:
        flags.append(f"--remote-debugging-port={port}")
    if profile:
        flags.append(f"--user-data-dir={profile}")
    return f"{EDGE} {' '.join(flags)} --no-first-run about:blank"


def P(pid: int, ppid: int, cmd: str, age: float = 3600.0) -> guard.Proc:
    return guard.Proc(pid, ppid, pid, age, cmd)


# ------------------------------------------------------------------------------------------------ what counts as one
def test_only_a_headless_main_browser_on_a_temp_profile_matches():
    assert guard.headless_browser(P(1, 1, edge())).port == 9455  # type: ignore[union-attr]
    assert guard.headless_browser(P(1, 1, edge(port=None))).port == 0  # type: ignore[union-attr]
    for pid, cmd in enumerate(
        [
            edge("nohead"),  # a browser with a window: never
            edge(profile="/Users/ayman/Library/Application Support/Microsoft Edge"),  # his profile
            edge(profile="/Users/ayman/dev/some-project/profile"),  # not a temp folder
            edge(profile=""),  # no profile named: his default
            edge(profile="/private/tmp/x/../../Users/ayman/Library/Application Support/Edge"),
            f"{EDGE} Helper --type=renderer --headless=new --user-data-dir={SCRATCH}",  # a helper
            "/usr/bin/python3 scripts/console_qa.py --headless=new --user-data-dir=/tmp/x",  # not a browser
        ],
        start=10,
    ):
        assert guard.headless_browser(P(pid, 1, cmd)) is None, cmd
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome --headless --user-data-dir=/var/folders/ab/T/p"
    assert guard.headless_browser(P(2, 1, chrome)) is not None


def test_the_client_check_calls_lsof_by_its_full_path_and_reads_its_pids(monkeypatch):
    """launchd's PATH has no /usr/sbin: a bare `lsof` is not found there, and "cannot tell" means no browser is ever reaped."""
    seen: list[list[str]] = []

    def fake_run(cmd, **kw):
        seen.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, "p123\nn127.0.0.1:9455->127.0.0.1:50000\np456\n", ""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert guard.client_pids(9455) == {123, 456}
    assert seen[0][0] == guard.lsof_path() and "-iTCP:9455" in seen[0]
    assert guard.lsof_path("darwin") == "/usr/sbin/lsof"
    assert guard.lsof_path("linux").startswith("/")
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError())
    )
    assert guard.client_pids(9455) is None


# ------------------------------------------------------------------------------------------------ the reaper
def reaper(procs, clients, sent, cpu=None):
    clock = {"t": T0}

    def aging():  # the processes get older as the test's clock moves
        return [dataclasses.replace(p, age_s=p.age_s + clock["t"] - T0) for p in procs]

    r = guard.Reaper(procs=aging, tags=lambda: {}, kill=lambda pid, sig: sent.append((pid, sig)), log=lambda e, **k: sent.append((e, k.get("signal"))), state=None)  # fmt: skip
    r.clients = clients
    r.clock = clock  # type: ignore[attr-defined]
    cpu = cpu if cpu is not None else {}
    r.cputime = lambda: {
        p.pid: cpu.get(p.pid, 1.0) for p in procs
    }  # a flat counter unless the test moves it
    return r


def drive(r, start: float, seconds: float, step: float = 5.0, each=None) -> list[float]:
    """Sweep every `step` s from `start`; the times at which something was ended (a TERM)."""
    ended, t = [], start
    while t <= start + seconds:
        r.clock["t"] = t
        if each:
            each(t)
        if r.sweep_headless(t):
            ended.append(t)
        t += step
    return ended


def test_an_idle_orphaned_headless_browser_goes_after_ten_quiet_minutes_term_then_kill():
    sent: list = []
    r = reaper([P(86828, 1, edge())], lambda port: set(), sent)
    assert drive(r, T0, 590) == []  # quiet, but not yet for 10 minutes
    assert sent == []
    assert drive(r, T0 + 595, 10) == [T0 + 600]  # first sweep at/after 600 s of quiet
    assert (86828, signal.SIGTERM) in sent and ("headless_reaped", "TERM") in sent
    assert (86828, signal.SIGKILL) not in sent
    r.sweep_headless(T0 + 611)
    assert (86828, signal.SIGKILL) in sent and ("headless_reaped", "KILL") in sent


def test_the_production_window_is_three_hours(monkeypatch):
    monkeypatch.undo()
    assert (
        guard.HEADLESS_IDLE_S == 3 * 3600.0
    )  # sub-second commands every few minutes are invisible: wait longer than they pause


def test_a_script_that_names_the_port_or_the_profile_keeps_the_browser_alive_while_it_runs():
    """ULM's edge15e: a detached browser driven by light commands (0.2-0.4 CPU s, rarely connected at a sample). No burst, no client at any
    sample, but a long-running script's command line names the port / the profile: the browser is in use until the script is gone."""
    for naming in (
        "python3 edge15e.py --port 9455 --cmd shot",
        f"node drive.js --user-data-dir={SCRATCH} shot",
    ):
        sent: list = []
        script = P(5000, 4000, naming)
        procs = [
            P(86828, 1, edge()),
            P(86829, 86828, f"{EDGE} Helper --type=renderer --user-data-dir={SCRATCH}"),
            script,
        ]
        r = reaper(procs, lambda port: set(), sent)
        assert drive(r, T0, 3 * 600) == [], naming  # three windows, and the script is still there
        assert sent == []
        procs.remove(script)  # the test is over
        later = drive(r, T0 + 3 * 600 + 5, 700)
        assert len(later) == 1 and later[0] - (T0 + 3 * 600 + 5) == 600, (
            naming,
            later,
        )  # a fresh window from then


def test_the_browsers_own_helpers_and_unrelated_processes_do_not_count_as_users():
    sent: list = []
    procs = [
        P(86828, 1, edge()),
        P(
            86829,
            86828,
            f"{EDGE} Helper --type=renderer --user-data-dir={SCRATCH} --remote-debugging-port=9455",
        ),
        P(5000, 4000, "python3 other.py --port 94550"),  # another number
        P(5001, 4000, "node server.js 19455"),
    ]
    r = reaper(procs, lambda port: set(), sent)
    assert len(drive(r, T0, 605)) == 1


def test_an_attached_client_at_one_sample_restarts_the_window():
    """edge15e (ULM) connects per command: a browser with a client attached at one sample is in use."""
    sent: list = []
    attached = {"on": False}
    r = reaper([P(86828, 1, edge())], lambda port: {999} if attached["on"] else set(), sent)

    def poke(t):
        attached["on"] = abs(t - (T0 + 300)) < 1  # one instant in the middle of the quiet spell

    assert drive(r, T0, 790, each=poke) == []  # 790 s since the start, only 490 s since the poke
    later = drive(r, T0 + 795, 130, each=poke)
    assert len(later) == 1 and 600 <= later[0] - (T0 + 300) <= 605, later


def test_an_idle_edge_that_bursts_like_a_real_one_is_still_reaped():
    """Measured on the Mini (eng1 + eng2): an unused headless Edge adds 0.2-0.5 CPU s per 5 s sweep and bursts 1-11 CPU s in a sweep every
    1-2 minutes (tree 8 -> 31 processes). Mean ~0.1 core. No single sweep may keep it alive: it is reaped at the end of the window."""
    sent: list = []
    cpu = {86828: 5.0}
    r = reaper([P(86828, 1, edge())], lambda port: set(), sent, cpu)

    def tick(t):
        cpu[86828] += 0.25 + (5.0 if int(t - T0) % 90 == 0 else 0.0)  # a 5 CPU-s burst every 90 s

    assert drive(r, T0, 605, each=tick) == [T0 + 600]


def test_a_browser_that_is_busy_on_average_is_never_taken_for_idle():
    """No single burst, but 0.9 CPU s per 5 s (18% of a core) for ever: someone is using it."""
    sent: list = []
    cpu = {86828: 5.0}
    r = reaper([P(86828, 1, edge())], lambda port: set(), sent, cpu)

    def work(t):
        cpu[86828] += 0.9

    assert drive(r, T0, 2400, each=work) == [] and sent == []


def test_a_helper_that_ends_between_the_two_reads_does_not_restart_the_clock():
    sent: list = []
    procs = [P(7, 1, edge()), P(8, 7, "Microsoft Edge Helper --type=gpu-process")]
    r: Any = reaper(procs, lambda port: set(), sent)
    cpus = {7: 3.0, 8: 2.0}
    r.cputime = lambda: {
        pid: c
        for pid, c in cpus.items()
        if pid == 7 or r.clock["t"] == T0 or r.clock["t"] % 20 != 0
    }  # the helper's read is missing every 20 s after the first sweep
    assert drive(r, T0, 605) == [T0 + 600]


def test_a_reused_pid_starts_a_new_clock_and_unknown_cpu_or_clients_reap_nothing():
    sent: list = []
    procs = [P(7, 1, edge(), age=3600)]
    r = reaper(procs, lambda port: set(), sent)
    drive(r, T0, 500)
    procs[0] = P(7, 1, edge(), age=700)  # the pid now belongs to a browser started much later
    assert drive(r, T0 + 505, 100) == []  # would have been 600 s for the old one
    sent2: list = []
    r2 = reaper([P(8, 1, edge())], lambda port: set(), sent2)
    r2.cputime = lambda: {}  # ps failed
    assert drive(r2, T0, 700) == [] and sent2 == []
    r3 = reaper([P(9, 1, edge())], lambda port: None, sent2)  # lsof cannot tell
    assert drive(r3, T0, 700) == [] and sent2 == []


def test_once_told_to_go_the_browser_is_killed_even_if_it_burns_cpu_shutting_down():
    sent: list = []
    cpu = {86828: 5.0}
    r = reaper([P(86828, 1, edge())], lambda port: set(), sent, cpu)
    assert drive(r, T0, 600) == [T0 + 600]
    cpu[86828] += 3.0  # its shutdown works
    r.sweep_headless(T0 + 611)
    assert (86828, signal.SIGKILL) in sent


def test_a_browser_that_is_young_has_a_parent_has_a_client_or_cannot_be_checked_is_left_alone():
    sent: list = []
    procs = [
        P(
            1, 1, edge(port=9001, profile="/private/tmp/q/a1x"), age=60
        ),  # younger than the grace period
        P(
            2, 4000, edge(port=9002, profile="/private/tmp/q/a2x")
        ),  # its parent (a running script) is alive
        P(3, 1, edge(port=9003, profile="/private/tmp/q/a3x")),  # a client is attached
        P(4, 1, edge(port=9004, profile="/private/tmp/q/a4x")),  # lsof cannot tell
        P(5, 1, edge("nohead", port=9005, profile="/private/tmp/q/a5x")),  # has a window
        P(6, 1, edge(profile="/Users/ayman/Library/Application Support/Microsoft Edge", port=9006)),
        P(
            7, 1, edge(port=9007, profile="/private/tmp/q/a7x")
        ),  # only its own helper holds the port: idle -> the one that goes
        P(8, 7, "Microsoft Edge Helper --type=gpu-process"),
    ]
    holders = {9003: {777}, 9004: None, 9007: {7, 8}}
    r = reaper(procs, lambda port: holders.get(port, set()), sent)
    assert drive(r, T0, 605) == [T0 + 600]
    assert {pid for pid, _ in sent if isinstance(pid, int)} == {7}


def test_the_supervisor_cycle_runs_it_even_with_no_team_owner(monkeypatch):
    """The ULM browsers belonged to no registered member on this host: the sweep must not wait for an owner."""
    from hub_teams.supervisor import TeamSupervisor

    calls: list = []
    monkeypatch.setattr(guard, "read_procs", lambda: [P(5, 1, edge())])
    sup: Any = bare_supervisor()
    sup.clock = lambda: 100.0  # type: ignore[method-assign]
    sup._owners = lambda: {}  # type: ignore[method-assign]
    sup.reaper = type(
        "R",
        (),
        {"sweep_headless": lambda self, now, procs: calls.append(procs), "sweep": lambda *a: None},
    )()
    sup.budget = None  # type: ignore[assignment]
    monkeypatch.delenv("HUB_GUARD_HEADLESS", raising=False)
    TeamSupervisor.guard_cycle(sup)
    assert len(calls) == 1
    monkeypatch.setenv("HUB_GUARD_HEADLESS", "0")
    TeamSupervisor.guard_cycle(sup)
    assert len(calls) == 1


# ------------------------------------------------------------------------------------------------ agent-job
def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()[:1] != "Z"  # fmt: skip


def job(
    lane: str, script: str, tmp_path: Path, pressure: int = 1, timeout: float = 180
) -> subprocess.CompletedProcess[str]:
    """Run `agent-job <lane> -- bash -c script` against a throwaway state dir AND a pinned memory-pressure level: the heavy lanes hold
    while the machine reports pressure, which is real state of the Mini (a busy make check reaches "warn") and not what these tests are
    about (FLAKE: the job waited out the 180 s while the host was under pressure)."""
    level = tmp_path / "pressure"
    level.write_text(str(pressure))
    env = {
        **os.environ,
        "AGENT_JOBS_DIR": str(tmp_path / "j"),
        "AGENT_TEAM_AGENT": "eng",
        "AGENT_JOBS_PRESSURE_FILE": str(level),
    }
    env.pop("AGENT_JOBS_HELD", None)
    return subprocess.run([sys.executable, str(JOBS), lane, "--", "bash", "-c", script], env=env, capture_output=True, text=True, timeout=timeout)  # fmt: skip


def gone(pid: int, within: float = 5.0) -> bool:
    end = time.monotonic() + within
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.1)
    return not alive(pid)


def left_pid(tmp_path: Path, name: str) -> int:
    return int((tmp_path / name).read_text())


def test_a_finished_test_job_takes_what_it_left_in_its_group_with_it(tmp_path):
    pidfile = tmp_path / "bg"
    done = job(
        "test", f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}; exit 0", tmp_path
    )  # not holding our pipe open
    assert done.returncode == 0, done.stderr
    pid = left_pid(tmp_path, "bg")
    try:
        assert gone(pid), "the job left a process running behind it"
    finally:
        with pytest.MonkeyPatch.context():
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_a_heavy_job_holds_while_the_host_reports_memory_pressure_so_these_tests_pin_it(tmp_path):
    """The control for the flake: a heavy-lane job does not even start under memory pressure (warn = 2), which is why the helper pins level 1."""
    with pytest.raises(subprocess.TimeoutExpired):
        job("test", "exit 0", tmp_path, pressure=2, timeout=4)
    assert job("test", "exit 0", tmp_path, pressure=1, timeout=60).returncode == 0


def test_the_helper_runs_its_jobs_whatever_pressure_the_host_reports(tmp_path, monkeypatch):
    """Positive control: with the host (the environment) at warn pressure the old helper held for ever; this one pins its own level."""
    warn = tmp_path / "host-warn"
    warn.write_text("2")
    monkeypatch.setenv("AGENT_JOBS_PRESSURE_FILE", str(warn))
    (tmp_path / "run").mkdir()
    assert job("test", "exit 0", tmp_path / "run", timeout=60).returncode == 0


def test_a_finished_deploy_job_ends_only_a_headless_browser_it_left(tmp_path):
    svc, hl = tmp_path / "svc", tmp_path / "hl"
    script = f'sleep 300 >/dev/null 2>&1 & echo $! > {svc}; (exec -a "browser --headless=new" sleep 300 >/dev/null 2>&1) & echo $! > {hl}; exit 0'
    assert job("deploy", script, tmp_path).returncode == 0
    a, b = left_pid(tmp_path, "svc"), left_pid(tmp_path, "hl")
    try:
        assert gone(b), "the headless browser outlived its deploy job"
        assert alive(a), "a service a deploy started was ended"
    finally:
        for pid in (a, b):
            if alive(pid):
                os.kill(pid, signal.SIGKILL)
