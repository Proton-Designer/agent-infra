"""JOBS-LEASE (item 15, tests waited 9 h): a memory hold has a deadline, the wait is written while it lasts, a ticket belongs to one
process of one boot, a job has a run limit, an old ordinary job counts as urgent. A virtual clock: nothing here waits."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub_teams import jobs
from hub_teams.supervisor import TeamSupervisor

MIN = 60


class World:
    def __init__(self, root: Path, monkeypatch) -> None:
        self.root, self.now, self.sleeps, self.at = root, time.time(), 0, []
        self.pressure, self.free = root / "pressure", root / "free"
        self.pressure.write_text("1")
        self.free.write_text("80")
        for k in (
            jobs.HELD,
            jobs.WORKERS,
            jobs.URGENT,
            jobs.RESULT_SESSION,
            "CLAUDE_CODE_SESSION_ID",
        ):
            monkeypatch.delenv(k, raising=False)
        for k, v in {
            "AGENT_JOBS_DIR": str(root / "jobs"),
            "AGENT_JOBS_PRESSURE_FILE": str(self.pressure),
            "AGENT_JOBS_FREE_FILE": str(self.free),
            "AGENT_JOBS_TEST_SLOTS": "2",
            "AGENT_TEAM_AGENT": "eng",
        }.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(jobs, "clock", lambda: self.now)
        monkeypatch.setattr(
            jobs, "time", SimpleNamespace(sleep=self.sleep, monotonic=time.monotonic)
        )
        monkeypatch.setattr(jobs, "POLL_S", 30.0)

    def sleep(self, seconds: float) -> None:
        self.sleeps += 1
        assert self.sleeps < 5000, "the job never got its turn"
        self.now += seconds
        for when, do in list(self.at):
            if self.now >= when:
                self.at.remove((when, do))
                do()

    def after(self, seconds: float, do) -> None:
        self.at.append((self.now + seconds, do))

    def ticket(
        self, urgent: bool = False, ago: float = 0, who: str = "eng", slot: str = "heavy", **extra
    ) -> Path:
        ns = int((self.now - ago) * 1e9)
        stamp = f"{0:020d}.{ns:020d}" if urgent else f"{ns:020d}"
        q = jobs.state_dir() / f"{slot}.queue"
        q.mkdir(exist_ok=True)
        p = q / f"{stamp}.{os.getpid()}"
        entry = {
            "who": who,
            "lane": "test",
            "since": self.now - ago,
            **jobs.identity(os.getpid()),
            **extra,
        }
        p.write_text(json.dumps(entry))
        return p

    def job(self, *, urgent: bool = False) -> tuple[int, str, float]:
        """Run a real job that says how many workers it got; returns (exit code, workers, virtual seconds waited)."""
        out, began = self.root / "workers", self.now
        code = f"import os,pathlib; pathlib.Path({str(out)!r}).write_text(os.environ['AGENT_JOBS_WORKERS'] + ' ' + os.environ['PYTEST_XDIST_AUTO_NUM_WORKERS'])"
        rc = jobs.run("test", [sys.executable, "-c", code], urgent=urgent)
        return rc, out.read_text(), self.now - began


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def test_at_warn_a_job_waits_twenty_minutes_then_runs_alone_with_two_workers(world, monkeypatch):
    world.pressure.write_text("2")
    taken = []
    real = jobs.subprocess.Popen

    def popen(*a, **kw):
        if kw.get("start_new_session"):
            taken.extend(n for n in ("heavy", "heavy-2") if jobs._try_lock(n) is None)
        return real(*a, **kw)

    monkeypatch.setattr(jobs.subprocess, "Popen", popen)
    rc, workers, waited = world.job()
    assert rc == 0 and workers == "2 2" and 20 * MIN <= waited < 22 * MIN
    assert taken == ["heavy", "heavy-2"]  # alone: nothing else can start beside it
    assert jobs.holder("heavy") == {} and jobs.holder("heavy-2") == {}


def test_the_hold_limit_is_a_setting(world, monkeypatch):
    monkeypatch.setenv("AGENT_JOBS_WARN_HOLD_S", "300")
    world.pressure.write_text("2")
    assert 300 <= world.job()[2] < 400


def test_pressure_that_clears_gives_a_normal_run(world):
    world.pressure.write_text("2")
    world.after(5 * MIN, lambda: world.pressure.write_text("1"))
    rc, workers, waited = world.job()
    assert rc == 0 and workers.split()[0] == str(jobs.workers_per_job()) and waited < 7 * MIN


def test_at_critical_it_holds_on_and_says_why_while_it_waits(world, capsys):
    world.pressure.write_text("4")
    seen = {}

    def look() -> None:
        seen["status"] = jobs.status()
        seen["oldest"] = jobs.oldest_wait()

    world.after(3 * 3600, look)
    world.after(3 * 3600 + MIN, lambda: world.pressure.write_text("1"))
    rc, _, waited = world.job()
    assert rc == 0 and waited >= 3 * 3600
    queued = seen["status"]["heavy"]["queued"][0]
    assert queued["why"] == "holding: memory pressure is critical" and queued["eta_s"] is None
    assert seen["oldest"]["who"] == "eng" and seen["oldest"]["waited_s"] >= 3 * 3600
    assert seen["oldest"]["why"] == "holding: memory pressure is critical"
    assert jobs.oldest_wait() is None
    assert "critical" in capsys.readouterr().err


def test_status_prints_the_reason_and_no_start_time(world, capsys):
    jobs._remember("heavy", 300)
    world.ticket(ago=120, why="holding: memory pressure is warn")
    jobs.main(["status"])
    out = capsys.readouterr().out
    assert "holding: memory pressure is warn" in out and "starts in" not in out


def test_running_alone_waits_for_what_is_already_running(world):
    world.pressure.write_text("2")
    other = jobs._try_lock("heavy-2")
    assert other is not None
    world.after(45 * MIN, lambda: os.close(other))
    rc, workers, waited = world.job()
    assert rc == 0 and workers == "2 2" and waited >= 45 * MIN


def test_an_urgent_job_goes_first_and_does_not_start_the_lease_over(world):
    world.pressure.write_text("2")
    behind = world.ticket(
        ago=30 * MIN, warn_since=world.now - 30 * MIN
    )  # has been held half an hour
    rc, workers, waited = world.job(urgent=True)
    assert rc == 0 and workers == "2 2" and waited < MIN and behind.exists()


def test_an_urgent_job_under_a_fresh_hold_waits_like_the_others(world):
    world.pressure.write_text("2")
    world.ticket(ago=5 * MIN, warn_since=world.now - 5 * MIN)
    assert 15 * MIN <= world.job(urgent=True)[2] < 17 * MIN


def test_an_ordinary_job_waiting_an_hour_counts_as_urgent(world):
    fresh = world.ticket(ago=10)
    old = world.ticket(ago=30 * MIN)
    urgent = world.ticket(urgent=True, ago=5)
    assert jobs._queue("heavy") == [urgent, old, fresh]
    world.now += 31 * MIN  # `old` is now over an hour old, and older than the urgent one
    assert jobs._queue("heavy") == [old, urgent, fresh]


def test_a_hung_job_is_stopped_at_its_lanes_limit(world, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_JOBS_TEST_LIMIT_S", "600")

    def moving() -> float:  # each look at the clock is two minutes later
        world.now += 2 * MIN
        return world.now

    monkeypatch.setattr(jobs, "clock", moving)
    monkeypatch.setattr(jobs, "POLL_S", 0.05)
    mark = world.root / "outlived"
    rc = jobs.run(
        "test", [sys.executable, "-c", f"import time; time.sleep(60); open({str(mark)!r}, 'w')"]
    )
    assert rc == jobs.TIMED_OUT and not mark.exists()
    assert "longer than the test limit" in capsys.readouterr().err
    assert jobs.holder("heavy") == {}


@pytest.mark.parametrize(
    ("change", "kept"),
    [
        ({}, True),
        ({"boot": "an-earlier-boot"}, False),  # after a reboot the number belongs to somebody else
        ({"start": 1000.0}, False),  # the waiter was killed and its number reused
    ],
)
def test_a_ticket_belongs_to_one_process_of_one_boot(world, change, kept):
    p = world.ticket(**change)
    assert (jobs._queue("heavy") == [p]) is kept and p.exists() is kept


def test_a_ticket_without_identity_needs_a_process_older_than_itself(world):
    started = jobs.proc_start(os.getpid())
    assert started is not None and 0 <= world.now - started < 24 * 3600
    q = jobs.state_dir() / "heavy.queue"
    q.mkdir(exist_ok=True)
    mine = (
        q / f"{int(world.now * 1e9):020d}.{os.getpid()}"
    )  # an older copy of the tool, still waiting
    reused = (
        q / f"{int((started - 3600) * 1e9):020d}.{os.getpid()}"
    )  # written before this process existed
    for p in (mine, reused):
        p.write_text(json.dumps({"who": "old"}))
    assert jobs._queue("heavy") == [mine] and not reused.exists()


def test_a_stale_first_ticket_does_not_block_the_lane(world):
    world.ticket(ago=100, boot="an-earlier-boot")
    assert world.job()[2] < MIN


@pytest.mark.parametrize(
    ("psi", "avail", "level"),
    [("some avg10=0.00 x\nfull avg10=0.00 x", 1, 1), ("some avg10=25.00\nfull avg10=2.00", 90, 2),
     ("some avg10=60.00\nfull avg10=30.00", 90, 4), (None, 50, 1), (None, 15, 2), (None, 5, 4)],
)  # fmt: skip
def test_linux_pressure_comes_from_stall_time_or_available_memory(tmp_path, psi, avail, level):
    p, m = tmp_path / "psi", tmp_path / "meminfo"
    if psi:
        p.write_text(psi)
    m.write_text(f"MemTotal: 100 kB\nMemAvailable: {avail} kB\n")
    assert jobs.linux_pressure(p, m) == level
    assert jobs.linux_pressure(tmp_path / "no", tmp_path / "no") is None


@pytest.mark.parametrize(("cores", "workers"), [(8, 3), (12, 5), (2, 1), (64, 31)])
def test_workers_come_from_the_machines_cores(world, monkeypatch, cores, workers):
    monkeypatch.delenv("AGENT_JOBS_CORE_BUDGET", raising=False)
    monkeypatch.setattr(jobs.os, "cpu_count", lambda: cores)
    assert jobs.workers_per_job() == workers


def test_the_supervisor_reports_a_wait_of_ten_minutes_or_more(world):
    sup = TeamSupervisor.__new__(TeamSupervisor)
    assert sup.queue_metrics() == {}
    world.ticket(ago=5 * MIN, why="waiting in line")
    assert sup.queue_metrics() == {}
    world.ticket(ago=40 * MIN, who="eng2", why="holding: memory pressure is critical")
    got = sup.queue_metrics()["queue"]
    assert got["who"] == "eng2" and got["waited_s"] >= 40 * MIN and got["why"].endswith("critical")
