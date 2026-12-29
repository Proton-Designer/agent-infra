"""Item 15: the hold rule of agent-job. The real _wait_turn on a virtual clock. Each test asserts what should hold."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub.teams import waitmetrics
from hub_teams import jobs


class Clock:
    def __init__(self):
        self.t = 0.0

    def sleep(self, s):
        self.t += max(s, 30.0)  # coarser steps, same decisions
        if self.t > 9 * 3600:
            raise TimeoutError("nine hours, still holding")


@pytest.fixture
def lane(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.setenv("AGENT_JOBS_TEST_SLOTS", "2")
    c = Clock()
    said: list[str] = []
    monkeypatch.setattr(jobs.time, "sleep", c.sleep)
    monkeypatch.setattr(jobs.time, "monotonic", lambda: c.t)
    monkeypatch.setattr(jobs, "_say", said.append)
    q = jobs.state_dir() / "heavy.queue"
    q.mkdir(exist_ok=True)

    def ticket(stamp="1".zfill(20), pid=None):
        p = q / f"{stamp}.{pid or os.getpid()}"
        p.write_text(json.dumps({"who": "eng", "what": "suite", "since": 0}))
        return p

    return type(
        "L", (), {"clock": c, "said": said, "ticket": staticmethod(ticket), "dir": tmp_path}
    )


@pytest.mark.xfail(
    strict=True,
    reason="JOBS-LEASE: the lead dropped the run under warn (review-3: not shown safe); the hold rule stays",
)
def test_a_test_job_does_not_wait_nine_hours_on_a_warn_level(lane, monkeypatch):
    """warn, a third of memory free, nothing else running: the state of 27 Dec."""
    monkeypatch.setattr(jobs, "memory_pressure", lambda: 2)
    monkeypatch.setattr(jobs, "free_memory_pct", lambda: 34)
    try:
        fd, _ = jobs._wait_turn("heavy", lane.ticket())
        os.close(fd)
    except TimeoutError as e:
        pytest.fail(f"{e}; it said only: {sorted(set(lane.said))}")


def test_a_ticket_whose_pid_was_reused_does_not_block_the_lane(lane, monkeypatch):
    """Tickets live in ~/.local/state: they survive a reboot or a SIGKILL. The pid then belongs to some other program (here: our parent)."""
    monkeypatch.setattr(jobs, "memory_pressure", lambda: 1)
    monkeypatch.setattr(jobs, "free_memory_pct", lambda: 80)
    lane.ticket("0".zfill(20) + "0", pid=os.getppid())
    try:
        fd, _ = jobs._wait_turn("heavy", lane.ticket())
        os.close(fd)
    except TimeoutError as e:
        pytest.fail(f"{e}; it said only: {sorted(set(lane.said))}")


def test_the_estimate_in_status_knows_that_the_lane_is_on_hold(lane, monkeypatch):
    monkeypatch.setattr(jobs, "memory_pressure", lambda: 2)
    (jobs.state_dir() / "heavy.durations").write_text("[300]")
    lane.ticket()
    s = jobs.status()
    assert s["heavy"]["queued"][0]["eta_s"] is None, s["heavy"]["queued"][0]


def test_a_wait_in_progress_is_visible_to_the_hub(tmp_path):
    """waits.jsonl is written when a job ENDS. Nine hours into a wait the hub's metric is still empty."""
    p = tmp_path / "pressure"
    p.write_text("2")
    e = {**os.environ, "AGENT_JOBS_DIR": str(tmp_path / "jobs"), "AGENT_JOBS_PRESSURE_FILE": str(p),
         "AGENT_TEAM_AGENT": "eng"}  # fmt: skip
    e.pop(jobs.HELD, None)
    proc = subprocess.Popen(
        [sys.executable, jobs.__file__, "test", "--", "/usr/bin/true"],
        env=e,
        stderr=subprocess.PIPE,
    )
    try:
        time.sleep(3)
        assert proc.poll() is None  # it holds
        got = waitmetrics.read_waits(tmp_path / "jobs" / "waits.jsonl", 0, time.time())
        assert got.get("eng"), "the hub sees no waiting at all"
    finally:
        proc.terminate()
        proc.wait(10)


def test_memory_pressure_is_known_off_macos():
    """Linux host: the sysctl does not exist, so the level is always 1 and a heavy job starts at any memory."""
    if Path("/proc/meminfo").exists():
        r = subprocess.run(
            ["grep", "-c", "meminfo\\|/proc/pressure", jobs.__file__],
            capture_output=True,
            text=True,
        )
        src = Path(jobs.__file__).read_text()
        body = src[src.index("def memory_pressure") : src.index("def free_memory_pct")]
        assert "/proc" in body, (
            f"memory_pressure() has no Linux path ({r.stdout.strip()} mention elsewhere)"
        )


def test_the_core_budget_follows_the_machine(monkeypatch):
    monkeypatch.setenv("AGENT_JOBS_TEST_SLOTS", "1")
    monkeypatch.delenv("AGENT_JOBS_CORE_BUDGET", raising=False)
    monkeypatch.setattr(os, "cpu_count", lambda: 8)
    assert jobs.workers_per_job() <= 8
