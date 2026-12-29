"""Reviewer 3, item 15: when does a ticket really outlive its process?"""

import os
import signal
import subprocess
import sys
import time

import pytest

from hub_teams import jobs


def start(tmp_path, level="2"):
    (tmp_path / "p").write_text(level)
    e = {
        **os.environ,
        "AGENT_JOBS_DIR": str(tmp_path / "jobs"),
        "AGENT_JOBS_PRESSURE_FILE": str(tmp_path / "p"),
        "AGENT_JOBS_FREE_FILE": str(tmp_path / "f"),
        "AGENT_JOBS_TEST_SLOTS": "1",
    }
    (tmp_path / "f").write_text("80")
    e.pop(jobs.HELD, None)
    return subprocess.Popen(
        [sys.executable, jobs.__file__, "test", "--", "/usr/bin/true"],
        env=e,
        stderr=subprocess.DEVNULL,
    ), e


def tickets(tmp_path):
    return sorted(p.name for p in (tmp_path / "jobs/heavy.queue").iterdir())


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
def test_an_orderly_shutdown_removes_the_ticket(tmp_path, sig):
    p, _ = start(tmp_path)
    time.sleep(1.5)
    assert len(tickets(tmp_path)) == 1
    p.send_signal(sig)
    p.wait(5)
    assert tickets(tmp_path) == []


def test_sigkill_leaves_it_and_the_next_look_removes_it_while_the_pid_is_unused(tmp_path):
    p, e = start(tmp_path)
    time.sleep(1.5)
    p.kill()
    p.wait()
    assert len(tickets(tmp_path)) == 1
    subprocess.run([sys.executable, jobs.__file__, "status"], env=e, capture_output=True)
    assert tickets(tmp_path) == []


def test_a_stopped_waiter_does_not_block_the_lane(tmp_path):
    """alive, right pid, right start time, right boot: the author's ticket identity accepts it"""
    a, e = start(tmp_path)
    time.sleep(1.5)
    a.send_signal(signal.SIGSTOP)
    (tmp_path / "p").write_text("1")
    b = subprocess.Popen(
        [sys.executable, jobs.__file__, "test", "--", "/usr/bin/true"],
        env=e,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert b.wait(6) == 0
    finally:
        a.kill()
        a.wait()
        b.kill()
        b.wait()
