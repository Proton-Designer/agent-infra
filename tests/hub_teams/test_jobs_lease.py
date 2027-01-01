"""JOBS-LEASE (item 15, tests waited 9 h): the wait is written while it lasts, a ticket belongs to the process that holds its lock,
a job has a run limit and a recorded peak memory, an old ordinary job counts as urgent. A virtual clock: nothing here waits."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import subprocess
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
        self.held: list[int] = []  # the locks this test holds as a live waiter would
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

    def ticket(self, urgent: bool = False, ago: float = 0, who: str = "eng", **extra) -> Path:
        ns = int((self.now - ago) * 1e9)
        stamp = f"{0:020d}.{ns:020d}" if urgent else f"{ns:020d}"
        q = jobs.state_dir() / "heavy.queue"
        q.mkdir(exist_ok=True)
        p = q / f"{stamp}.{os.getpid()}"
        entry = {"who": who, "lane": "test", "since": self.now - ago, "pid": os.getpid(), **extra}
        p.write_text(json.dumps(entry))
        if entry.get("lock"):
            self.held.append(os.open(p, os.O_RDONLY))
            fcntl.flock(self.held[-1], fcntl.LOCK_EX)
        return p

    def job(self) -> tuple[int, str, float]:
        """Run a real job that says how many workers it got; returns (exit code, workers, virtual seconds waited)."""
        out, began = self.root / "workers", self.now
        code = f"import os,pathlib; pathlib.Path({str(out)!r}).write_text(os.environ['AGENT_JOBS_WORKERS'])"
        rc = jobs.run("test", [sys.executable, "-c", code])
        return rc, out.read_text(), self.now - began


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


def waits() -> list[dict]:
    return [json.loads(x) for x in (jobs.state_dir() / "waits.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("level", ["2", "4"])
def test_a_hold_lasts_as_long_as_the_pressure_and_is_written_from_its_start(world, level):
    world.pressure.write_text(level)
    early: list[dict] = []
    world.after(1, lambda: early.extend(waits()))
    world.after(2 * 3600, lambda: world.pressure.write_text("1"))
    rc, workers, waited = world.job()
    assert rc == 0 and workers == str(jobs.workers_per_job()) and waited >= 2 * 3600
    assert early[0]["waiting"].startswith(
        "holding: memory pressure is"
    )  # there at once, not when it ends
    assert len(waits()) > 60 and "waiting" not in waits()[-1]


def test_status_and_the_oldest_wait_say_why_while_it_lasts(world):
    world.pressure.write_text("4")
    seen = {}

    def look() -> None:
        seen["status"] = jobs.status()
        seen["oldest"] = jobs.oldest_wait()

    world.after(3 * 3600, look)
    world.after(3 * 3600 + MIN, lambda: world.pressure.write_text("1"))
    assert world.job()[0] == 0
    queued = seen["status"]["heavy"]["queued"][0]
    assert queued["why"] == "holding: memory pressure is critical" and queued["eta_s"] is None
    assert seen["oldest"]["who"] == "eng" and seen["oldest"]["waited_s"] >= 3 * 3600
    assert seen["oldest"]["why"] == "holding: memory pressure is critical"
    assert jobs.oldest_wait() is None


def test_status_prints_the_reason_and_no_start_time(world, capsys):
    world.pressure.write_text("2")
    jobs._remember("heavy", 300)
    world.ticket(ago=120, why="holding: memory pressure is warn")
    jobs.main(["status"])
    out = capsys.readouterr().out
    assert "holding: memory pressure is warn" in out and "starts in" not in out


def test_an_ordinary_job_waiting_an_hour_counts_as_urgent(world):
    fresh = world.ticket(ago=10, lock=True)
    old = world.ticket(ago=30 * MIN, lock=True)
    urgent = world.ticket(urgent=True, ago=5, lock=True)
    assert jobs._queue("heavy") == [urgent, old, fresh]
    world.now += 31 * MIN  # `old` is now over an hour old, and older than the urgent one
    assert jobs._queue("heavy") == [old, urgent, fresh]


def test_while_an_older_copy_waits_the_order_is_its_order(world):
    """eng2's deadlock: it put the new urgent ticket first, this copy put its hour-old one first, and neither started."""
    theirs = world.ticket(ago=2 * 3600)  # an older copy's: no lock in it
    urgent = world.ticket(urgent=True, ago=5, lock=True)
    assert (
        jobs._queue("heavy") == [urgent, theirs] == sorted([theirs, urgent], key=lambda p: p.name)
    )
    theirs.unlink()
    aged = world.ticket(ago=2 * 3600, lock=True)
    assert jobs._queue("heavy") == [aged, urgent]  # only new copies: ageing counts again


def test_a_long_job_lets_the_shorter_ones_go_first_for_twenty_minutes(world):
    full = world.ticket(ago=5 * MIN, lock=True, order=jobs.ORDER, long=True)
    short = world.ticket(ago=1 * MIN, lock=True, order=jobs.ORDER)
    urgent = world.ticket(urgent=True, ago=0, lock=True, order=jobs.ORDER)
    assert jobs._queue("heavy") == [urgent, short, full]
    world.now += 15 * MIN  # the full check has waited 20 minutes: nothing passes it any more
    late = world.ticket(ago=0, lock=True, order=jobs.ORDER)
    assert jobs._queue("heavy") == [urgent, full, short, late] or jobs._queue("heavy") == [full, urgent, short, late]  # fmt: skip


def test_while_a_copy_that_knows_no_long_jobs_waits_it_is_first_come_first_served(world):
    full = world.ticket(ago=5 * MIN, lock=True, order=jobs.ORDER, long=True)
    theirs = world.ticket(ago=1 * MIN, lock=True)
    assert jobs._queue("heavy") == [full, theirs]


def test_a_command_is_long_when_it_took_long_or_is_a_full_check(world):
    assert jobs._is_long(["make", "check"]) and jobs._is_long(["/usr/bin/make", "-k", "check"])
    slow = ["pytest", "-q", "tests"]
    assert not jobs._is_long(slow) and not jobs._is_long(["make", "handin"])
    jobs._remember_length(slow, 601)
    assert jobs._is_long(slow) and not jobs._is_long([*slow, "-x"])
    jobs._remember_length(slow, 30)
    assert not jobs._is_long(slow)
    assert "pytest" not in (jobs.state_dir() / "lengths.json").read_text()  # a digest, no command
    for n in range(400):
        jobs._remember_length([str(n)], 700)
    assert len(jobs._lengths()) <= 301


def test_a_full_check_that_would_fail_at_once_never_queues(world, monkeypatch, capfd):
    (world.root / "Makefile").write_text("static:\n\t@echo looked; test -e fine\n\ncheck:\n\t@echo ran-it-all\n")  # fmt: skip
    monkeypatch.chdir(world.root)
    assert jobs.run("test", ["make", "check"]) == 2
    out = capfd.readouterr()
    # not a word of this test's own name: make prints the folder it enters, and that is called after the test
    assert "looked" in out.out and "ran-it-all" not in out.out and "not queued" in out.err + out.out
    assert not (jobs.state_dir() / "waits.jsonl").exists()
    (world.root / "fine").touch()
    assert jobs.run("test", ["make", "check"]) == 0
    assert "ran-it-all" in capfd.readouterr().out
    (world.root / "fine").unlink()
    world.free.write_text("80")
    (world.root / "Makefile").write_text("check:\n\t@echo full\n")  # a repo without it: as before
    assert jobs.run("test", ["make", "check"]) == 0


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


def test_a_ticket_is_its_waiters_while_the_waiter_holds_its_lock(world):
    q = jobs.state_dir() / "heavy.queue"
    q.mkdir(exist_ok=True)
    p = q / f"{int(world.now * 1e9):020d}.{os.getppid()}"
    fd = jobs._make_ticket(p, {"who": "eng"})
    assert jobs._queue("heavy") == [p]
    jobs._update_ticket(p, {"who": "eng", "lock": True, "why": "x"})
    assert jobs._queue("heavy") == [p]  # an update keeps the lock
    os.close(fd)  # the waiter died (or the machine rebooted): the number is alive, somebody else's
    assert jobs._queue("heavy") == [] and not p.exists()


def test_a_ticket_of_an_older_copy_needs_a_process_older_than_itself(world):
    info = jobs.proc_info(os.getppid())
    assert info is not None and info[0] <= world.now and not info[1]
    q = jobs.state_dir() / "heavy.queue"
    q.mkdir(exist_ok=True)
    live = q / f"{int(world.now * 1e9):020d}.{os.getppid()}"  # an older copy, still waiting
    reused = (
        q / f"{int((info[0] - 3600) * 1e9):020d}.{os.getppid()}"
    )  # written before this process existed
    for p in (live, reused):
        p.write_text(json.dumps({"who": "old"}))
    assert jobs._queue("heavy") == [live] and not reused.exists()


def test_a_stale_first_ticket_does_not_block_the_lane(world):
    world.ticket(ago=100, lock=True)
    os.close(world.held.pop())  # its waiter is gone: it says it was locked, and nobody holds it
    assert world.job()[2] < MIN


def test_a_stop_that_lands_while_the_job_is_being_started_still_stops_it(world, monkeypatch):
    real, started = jobs.subprocess.Popen, []

    def popen(*a, **kw):
        child = real(*a, **kw)
        if kw.get("start_new_session"):
            started.append(child)
            os.kill(os.getpid(), signal.SIGTERM)  # before run() has the child in hand
        return child

    monkeypatch.setattr(jobs.subprocess, "Popen", popen)
    rc = jobs.run("test", ["/bin/sleep", "60"])
    assert rc == 128 + signal.SIGTERM and started[0].poll() is not None


# 64 MB, written; then wait for a file, so the sample that counts is taken while the job surely holds it (no sleep to race)
HOLDS_64_MB = (
    "import os,pathlib,sys,time; x = os.urandom(64 << 20); pathlib.Path(sys.argv[1]).touch(); end = time.monotonic() + 60\n"
    "while not os.path.exists(sys.argv[2]) and time.monotonic() < end: time.sleep(0.02)"
)


def test_the_peak_memory_of_a_job_is_kept_per_lane(world, monkeypatch, capsys):
    monkeypatch.setattr(jobs, "POLL_S", 0.05)
    monkeypatch.setattr(jobs, "PEAK_EVERY_S", 0.0)
    ready, sampled = world.root / "ready", world.root / "sampled"
    real = jobs.tree_memory_mb

    def sample(pid: int) -> int:
        holding = ready.exists()
        mb = real(pid)
        if holding:
            sampled.touch()
        return mb

    monkeypatch.setattr(jobs, "tree_memory_mb", sample)
    assert jobs.run("test", [sys.executable, "-c", HOLDS_64_MB, str(ready), str(sampled)]) == 0
    assert sampled.exists() and jobs.status()["heavy"]["peak_mb"]["test"] >= 60
    jobs.main(["status"])
    assert "peak memory" in capsys.readouterr().out


def test_memory_the_os_has_taken_out_of_ram_still_counts(monkeypatch):
    """What made the test above fail now and then: under pressure a waiting process of 64 MB shows 7 MB resident."""
    child = subprocess.Popen(
        [sys.executable, "-c", "x = bytearray(64 << 20); print('ready', flush=True); input()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
    )  # fmt: skip
    try:
        assert child.stdout is not None and child.stdout.readline() == "ready\n"
        ps = subprocess.run

        def nothing_resident(argv, **kw):
            done = ps(argv, **kw)
            done.stdout = "".join(
                " ".join([*x.split()[:3], "0"]) + "\n" for x in done.stdout.splitlines()
            )
            return done

        monkeypatch.setattr(jobs.subprocess, "run", nothing_resident)
        assert jobs.tree_memory_mb(child.pid) >= 60
    finally:
        child.kill()
        child.wait()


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


@pytest.mark.skipif(not Path("/usr/bin/python3").exists(), reason="no system Python here")
def test_the_system_python_runs_it_when_its_files_have_entries(world):
    """A session with no other Python on its PATH starts the tool with the system one (3.9 on the Mac), where a check written
    as `int | float` raises: the job then never ran. Both files that are read that way have something in them here."""
    folder = world.root / "jobs"
    folder.mkdir(exist_ok=True)
    (folder / "lengths.json").write_text(json.dumps({"abc": 5}))
    (folder / jobs.LINE_FILE).write_text(json.dumps({"at": time.time(), "cards": {}, "branches": {}, "members": {}}))  # fmt: skip
    ran = subprocess.run(
        ["/usr/bin/python3", jobs.__file__, "test", "--", "/bin/echo", "the job ran"],
        cwd=world.root,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert (ran.returncode, ran.stdout.strip()) == (0, "the job ran"), ran.stderr
    assert "TypeError" not in ran.stderr
