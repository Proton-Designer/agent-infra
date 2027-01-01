"""RM-4 step 1: agent-job says at each start what a door would say, and keeps peaks by kind. It holds nothing."""

from __future__ import annotations

import json
import sys

import pytest

from hub_teams import jobs


@pytest.mark.parametrize(
    "command,kind",
    [
        (["uv", "run", "--frozen", "pytest", "-q", "-p", "no:cacheprovider"], "pytest"),
        (["uv", "run", "--directory", "/x/wt", "--frozen", "pytest", "tests/a.py", "-q"], "pytest files"),
        (["/x/.venv/bin/python", "-m", "pytest", "tests"], "pytest files"),
        (["uv", "run", "python", "-m", "tests.e2e_page.run", "/private/tmp/secret-name"], "python -m tests.e2e_page.run"),
        (["uv", "run", "python", "/tmp/x/mutate.py", "--token", "hunter2"], "python mutate.py"),
        (["env", "A=1", "TOKEN=hunter2", "nice", "-n", "10", "make", "check"], "make check"),
        (["bash", "checks/rehearse.sh", "c85c6d58"], "bash rehearse.sh"),
        (["sh", "-c", "curl -H 'authorization: hunter2' x"], "sh -c"),
        (["make", "TAG=hunter2"], "make"),
        (["ruff", "check", "hub"], "ruff"),
        (["python3", "-c", "token = 'hunter2'"], "python3 -c"),
        (["python", "-u", "-c", "x='hunter2.py'"], "python -c"),
        (["bash", "-lc", "echo hunter2.sh"], "bash -c"),
        (["python", "-W", "ignore", "tools/a.py", "hunter2"], "python a.py"),
        (["python", "-", "hunter2"], "python"),
        (["docker", "--password", "hunter2", "login"], "docker"),
        (["cargo", "--token", "hunter2", "publish"], "cargo"),
        (["uv", "run", "--token", "hunter2", "pytest"], "uv run"),
        (["uv", "run", "--python=3.12", "--frozen", "pytest"], "pytest"),
        (["git", "push", "origin"], "git push"),
        ([], "?"),
    ],
)  # fmt: skip
def test_the_kind_says_what_ran_and_never_a_value(command, kind):
    assert jobs.kind_of(command) == kind
    assert "hunter2" not in jobs.kind_of(command)


@pytest.fixture
def host(tmp_path, monkeypatch):
    (tmp_path / "pressure").write_text("1")
    (tmp_path / "free").write_text("50")
    for name in (jobs.HELD, jobs.WORKERS, jobs.URGENT, jobs.RESULT_SESSION, jobs.SESSION):
        monkeypatch.delenv(name, raising=False)
    for name, value in {"AGENT_JOBS_DIR": str(tmp_path / "jobs"), "AGENT_JOBS_PRESSURE_FILE": str(tmp_path / "pressure"),
                        "AGENT_JOBS_FREE_FILE": str(tmp_path / "free"), "AGENT_TEAM_AGENT": "eng",
                        "AGENT_JOBS_MIN_FREE_GB": "1"}.items():  # fmt: skip
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(jobs, "_total_mb", lambda: 16000)
    monkeypatch.setattr(jobs, "PEAK_EVERY_S", 0.0)
    return tmp_path


def lines(host) -> list[dict]:
    return [json.loads(x) for x in (host / "jobs" / "door.jsonl").read_text().splitlines()]


def test_a_job_leaves_what_the_door_would_say_and_its_peak(host, monkeypatch):
    monkeypatch.setattr(jobs, "tree_memory_mb", lambda pid: 900)
    command = [sys.executable, "-c", "import time; time.sleep(1.5)"]
    assert jobs.run("test", command) == 0 and jobs.run("test", command) == 0
    first, done, second, _ = lines(host)
    assert (first["said"], first["why"], first["need_mb"]) == ("run", "no record of this kind yet", None)  # fmt: skip
    assert (
        done["done"] and done["peak_mb"] == 900 and done["rc"] == 0 and done["pid"] == first["pid"]
    )
    assert (second["said"], second["why"]) == ("run", "it used 900 MB, 8000 MB free")
    assert "time.sleep" not in (host / "jobs" / "door.jsonl").read_text()
    assert "time.sleep" not in (host / "jobs" / "kind-peaks.json").read_text()


def test_a_short_job_is_looked_at_more_than_once(host, monkeypatch):
    monkeypatch.setattr(jobs, "PEAK_EVERY_S", 5.0)
    seen = iter([50, 700, 900, 900, 900, 900])  # starting, then at work
    monkeypatch.setattr(jobs, "tree_memory_mb", lambda pid: next(seen, 900))
    assert jobs.run("test", [sys.executable, "-c", "import time; time.sleep(2.6)"]) == 0
    assert lines(host)[1]["peak_mb"] >= 700


def test_it_says_wait_and_the_job_still_runs(host):
    (host / "jobs").mkdir()
    (host / "free").write_text("20")  # 3200 MB free: under the 3 GB kept plus what it used
    kind = jobs.kind_of([sys.executable, "-c", "pass"])
    for peak in (100, 4000, 100, 100, 100, 100):
        jobs._remember_peak(kind, peak)
    assert jobs._kind_peaks()[kind] == [4000, 100, 100, 100, 100]
    assert jobs.run("test", [sys.executable, "-c", "pass"]) == 0
    said = lines(host)[0]
    assert said["said"] == "wait" and said["why"] == "3200 MB free; 3072 MB are kept, it used 4000 MB last time"  # fmt: skip


def test_a_door_that_fails_never_fails_the_job(host, monkeypatch, capsys):
    def broken(command):
        raise RuntimeError("no")

    monkeypatch.setattr(jobs, "door", broken)
    assert jobs.run("test", [sys.executable, "-c", "raise SystemExit(3)"]) == 3
    assert "could not write what it would say" in capsys.readouterr().err
    assert not (host / "jobs" / "door.jsonl").exists()


def test_the_file_is_moved_aside_when_it_grows(host, monkeypatch):
    (host / "jobs").mkdir()
    monkeypatch.setattr(jobs, "DOOR_BYTES", 10)
    for n in range(3):
        jobs._door_line({"n": n, "pad": "x" * 20})
    assert lines(host) == [{"n": 2, "pad": "x" * 20}]
    assert json.loads((host / "jobs" / "door.jsonl.1").read_text())["n"] == 1


class Watched:
    """One running job under a virtual clock: its CPU and who waits are what the test says."""

    def __init__(self, host, monkeypatch) -> None:
        self.now, self.queue = 1000.0, [host / "ticket"]
        self.cpu: int | None = 0
        monkeypatch.setattr(jobs, "clock", lambda: self.now)
        monkeypatch.setattr(
            jobs, "job_cpu", lambda pids: {} if self.cpu is None else {pids[0]: self.cpu}
        )
        monkeypatch.setattr(jobs, "_queue", lambda slot: self.queue)
        (host / "jobs").mkdir(exist_ok=True)
        self.note = host / "jobs" / "heavy.holder"
        self.idle = jobs._Idle(4321, jobs.HEAVY, self.note, {"who": "eng", "card": "c1"})

    def run(self, seconds: float) -> None:
        end = self.now + seconds
        while self.now < end:
            self.now += jobs.IDLE_LOOK_S
            self.idle.look()


def test_a_job_that_does_nothing_for_five_minutes_while_others_wait_is_named_once(
    host, monkeypatch
):
    job = Watched(host, monkeypatch)
    job.cpu = 1
    job.run(jobs.IDLE_AFTER_S - jobs.IDLE_LOOK_S)
    assert not (host / "jobs" / "door.jsonl").exists() and not job.note.exists()
    job.run(900)
    (line,) = lines(host)
    assert (line["who"], line["card"], line["would"], line["waiting"]) == (
        "eng",
        "c1",
        "ask its owner",
        1,
    )
    assert line["idle_s"] >= jobs.IDLE_AFTER_S and json.loads(job.note.read_text())["idle_since"]
    job.cpu = 80  # it works again: status stops saying it, the line stays as it was
    job.run(60)
    assert "idle_since" not in json.loads(job.note.read_text()) and len(lines(host)) == 1


@pytest.mark.parametrize("why", ["it works", "nobody waits", "ps failed"])
def test_no_line_for_a_job_that_works_or_that_nobody_waits_for(host, monkeypatch, why):
    job = Watched(host, monkeypatch)
    if why == "it works":
        job.cpu = jobs.IDLE_CPU_PCT
    elif why == "nobody waits":
        job.queue = []
    else:
        job.cpu = None
    job.run(1200)
    assert not (host / "jobs" / "door.jsonl").exists() and not job.note.exists()


def test_a_burst_of_work_starts_the_five_minutes_again(host, monkeypatch):
    job = Watched(host, monkeypatch)
    for _ in range(4):
        job.run(jobs.IDLE_AFTER_S - 60)
        job.cpu = 50
        job.run(jobs.IDLE_LOOK_S)
        job.cpu = 0
    assert not (host / "jobs" / "door.jsonl").exists()


def test_status_says_which_running_job_is_idle(host, monkeypatch, capsys):
    held = {"who": "eng", "lane": "test", "what": "a slow one", "since": jobs.clock() - 900, "pid": 1, "idle_since": jobs.clock() - 600}  # fmt: skip
    empty = {"slots": [], "of": 1, "queued": [], "peak_mb": {}}
    said = {jobs.HEAVY: {**empty, "slots": [held], "queued": [{"who": "other", "position": 1, "eta_s": None}]}, "deploy": empty,
            "memory_pressure": 1, "memory_free_pct": 50, "disk_free_gb": None, "disk_hold": "", jobs.DRILL: empty}  # fmt: skip
    monkeypatch.setattr(jobs, "status", lambda: said)
    assert jobs.main(["status"]) == 0
    assert "idle 10 min while others wait: would ask eng" in capsys.readouterr().out
