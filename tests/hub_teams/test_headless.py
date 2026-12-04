"""HEADLESS-ORPHAN: an orphaned headless browser on a temp profile is reaped (never Ayman's browser), and a finished agent-job
takes what it left in its process group with it."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from hub_teams import guard, jobs

JOBS = Path(jobs.__file__)
EDGE = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
SCRATCH = "/private/tmp/claude-501/-Users-x-dev-ulm/abc/scratchpad/edge15e/profile-e"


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
    assert seen[0][0] == "/usr/sbin/lsof" and "-iTCP:9455" in seen[0]
    monkeypatch.setattr(
        subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError())
    )
    assert guard.client_pids(9455) is None


# ------------------------------------------------------------------------------------------------ the reaper
def reaper(procs, clients, sent):
    r = guard.Reaper(procs=lambda: procs, tags=lambda: {}, kill=lambda pid, sig: sent.append((pid, sig)), log=lambda e, **k: sent.append((e, k.get("signal"))), state=None)  # fmt: skip
    r.clients = clients
    return r


def test_an_idle_orphaned_headless_browser_is_ended_by_pid_term_then_kill():
    sent: list = []
    procs = [P(86828, 1, edge())]
    r = reaper(procs, lambda port: set(), sent)
    assert [h.pid for h in r.sweep_headless(100.0)] == [86828]
    assert (86828, signal.SIGTERM) in sent and ("headless_reaped", "TERM") in sent
    r.sweep_headless(105.0)  # not yet
    assert (86828, signal.SIGKILL) not in sent
    r.sweep_headless(111.0)
    assert (86828, signal.SIGKILL) in sent and ("headless_reaped", "KILL") in sent


def test_a_browser_that_is_young_has_a_parent_has_a_client_or_cannot_be_checked_is_left_alone():
    sent: list = []
    procs = [
        P(1, 1, edge(port=9001), age=60),  # younger than the grace period
        P(2, 4000, edge(port=9002)),  # its parent (a running script) is alive
        P(3, 1, edge(port=9003)),  # a client is attached
        P(4, 1, edge(port=9004)),  # lsof cannot tell
        P(5, 1, edge("nohead", port=9005)),  # has a window
        P(6, 1, edge(profile="/Users/ayman/Library/Application Support/Microsoft Edge", port=9006)),
        P(7, 1, edge(port=9007)),  # only its own helper holds the port: idle -> the one that goes
        P(8, 7, "Microsoft Edge Helper --type=gpu-process"),
    ]
    holders = {9003: {777}, 9004: None, 9007: {7, 8}}
    r = reaper(procs, lambda port: holders.get(port, set()), sent)
    assert [h.pid for h in r.sweep_headless(100.0)] == [7]
    assert {pid for pid, _ in sent if isinstance(pid, int)} == {7}


def test_the_supervisor_cycle_runs_it_even_with_no_team_owner(monkeypatch):
    """The ULM browsers belonged to no registered member on this host: the sweep must not wait for an owner."""
    from hub_teams.supervisor import TeamSupervisor

    calls: list = []
    monkeypatch.setattr(guard, "read_procs", lambda: [P(5, 1, edge())])
    sup: Any = object.__new__(TeamSupervisor)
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


def job(lane: str, script: str, tmp_path: Path) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "AGENT_JOBS_DIR": str(tmp_path / "j"), "AGENT_TEAM_AGENT": "eng"}
    env.pop("AGENT_JOBS_HELD", None)
    return subprocess.run([sys.executable, str(JOBS), lane, "--", "bash", "-c", script], env=env, capture_output=True, text=True, timeout=60)  # fmt: skip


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
    done = job("test", f"sleep 300 & echo $! > {pidfile}; exit 0", tmp_path)
    assert done.returncode == 0, done.stderr
    pid = left_pid(tmp_path, "bg")
    try:
        assert gone(pid), "the job left a process running behind it"
    finally:
        with pytest.MonkeyPatch.context():
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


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
