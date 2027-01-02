"""J8: Docker's machine is small, so the test queue gives it out to one big user at a time. Real `agent-job` processes on a job
folder of their own; the free memory in "Docker" is a file, and no real Docker is read."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub_teams import jobs

JOBS = Path(jobs.__file__)
CARD = "01MB7F39XP2Q86DSBE57KSM18M"


class World:
    def __init__(self, root: Path) -> None:
        self.root, self.jobs = root, root / "jobs"
        self.jobs.mkdir()
        (root / "pressure").write_text("1")
        (root / "free").write_text("80")
        self.docker = root / "docker-free"
        self.docker.write_text("1500")
        gone = (jobs.HELD, jobs.WORKERS, jobs.URGENT, "CLAUDE_CODE_SESSION_ID", jobs.RESULT_SESSION)
        self.env = {k: v for k, v in os.environ.items() if k not in gone} | {
            "AGENT_JOBS_DIR": str(self.jobs),
            "AGENT_JOBS_PRESSURE_FILE": str(root / "pressure"),
            "AGENT_JOBS_FREE_FILE": str(root / "free"),
            "AGENT_JOBS_DOCKER_FREE_FILE": str(self.docker),
            "AGENT_JOBS_DOCKER_LOOK_S": "0",
            "AGENT_JOBS_TEST_SLOTS": "2",
        }
        self.procs: list[subprocess.Popen] = []

    def start(self, who: str, *args: str) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, str(JOBS), *args],
            env=self.env | {"AGENT_TEAM_AGENT": who},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        self.procs.append(proc)
        return proc

    def job(self, who: str, name: str, *flags: str, lane: str = "test") -> subprocess.Popen:
        """A job that says it started (`<name>.up`), and runs until `<name>.go` is there."""
        up, go = self.root / f"{name}.up", self.root / f"{name}.go"
        code = f"import pathlib,time; pathlib.Path({str(up)!r}).touch()\nwhile not pathlib.Path({str(go)!r}).exists(): time.sleep(0.05)"
        return self.start(who, lane, *flags, "--what", name, "--", sys.executable, "-c", code)

    def up(self, name: str) -> bool:
        return (self.root / f"{name}.up").exists()

    def end(self, name: str) -> None:
        (self.root / f"{name}.go").touch()

    def status(self) -> dict:
        r = subprocess.run([sys.executable, str(JOBS), "status", "--json"], env=self.env, capture_output=True, text=True, timeout=20)  # fmt: skip
        return json.loads(r.stdout)

    def why(self, name: str) -> str:
        """What the job waiting for Docker says."""
        return next((str(e.get("why", "")) for e in self.status()["docker"]["queued"] if e["what"] == name), "")  # fmt: skip


def wait_for(check, seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < end, "it did not come to pass"
        time.sleep(0.05)


@pytest.fixture
def w(tmp_path):
    world = World(tmp_path)
    yield world
    for proc in world.procs:
        if proc.poll() is None:
            proc.terminate()
    for proc in world.procs:
        proc.communicate(timeout=30)


def test_one_at_a_time_and_an_ordinary_test_does_not_stand_behind_the_waiting_one(w):
    w.job("eng1", "first", "--docker")
    wait_for(lambda: w.up("first"))
    w.job("eng2", "second", "--docker")
    wait_for(lambda: w.why("second") == "Docker is in use by eng1: first")
    got = w.status()["docker"]
    assert got["holder"]["what"] == "first" and [e["what"] for e in got["queued"]] == ["second"]
    w.job("eng3", "plain")  # the second test slot is free: it goes past
    wait_for(lambda: w.up("plain"))
    assert not w.up("second")
    w.end("plain")
    w.end("first")
    wait_for(lambda: w.up("second"))
    w.end("second")
    wait_for(lambda: all(p.poll() is not None for p in w.procs))
    assert w.status()["docker"] == {"holder": None, "queued": []}
    assert not (w.jobs / "docker.holder").exists()  # no note left to be read as a job still running


def test_the_release_and_an_urgent_job_go_first(w):
    (w.jobs / jobs.LINE_FILE).write_text(json.dumps({"at": time.time(), "cards": {CARD: {"team": "one"}}, "branches": {}, "members": {}}))  # fmt: skip
    (w.jobs / jobs.MARK_FILE).write_text(json.dumps({"one": {"card": CARD, "at": time.time()}}))
    w.job("eng1", "running", "--docker")
    wait_for(lambda: w.up("running"))
    w.job("eng2", "ordinary", "--docker")
    wait_for(lambda: w.why("ordinary") != "")
    w.job("lead", "release", "--docker", "--card", CARD)
    wait_for(lambda: w.why("release") != "")
    assert [e["what"] for e in w.status()["docker"]["queued"]] == ["release", "ordinary"]
    w.end("running")
    wait_for(lambda: w.up("release"))
    w.job("eng3", "hurry", "--docker", "--urgent")
    wait_for(lambda: w.why("hurry") != "")
    assert [e["what"] for e in w.status()["docker"]["queued"]] == ["hurry", "ordinary"]
    w.end("release")
    wait_for(lambda: w.up("hurry"))
    assert not w.up("ordinary")


def test_one_that_has_the_turn_and_no_slot_yet_gives_it_to_an_urgent_one(w):
    w.env["AGENT_JOBS_TEST_SLOTS"] = "1"
    w.job("eng1", "plain")
    wait_for(lambda: w.up("plain"))
    w.job("eng2", "ordinary", "--docker")  # has the Docker turn, waits for the test slot
    wait_for(lambda: (w.status()["docker"]["holder"] or {}).get("what") == "ordinary")
    w.job("eng3", "hurry", "--docker", "--urgent")
    wait_for(lambda: (w.status()["docker"]["holder"] or {}).get("what") == "hurry")
    w.end("plain")
    wait_for(lambda: w.up("hurry"))
    assert not w.up("ordinary")
    w.end("hurry")
    wait_for(lambda: w.up("ordinary"))


def test_one_that_waits_for_its_lane_s_slot_lets_a_job_that_can_start_go_first(w):
    w.job("eng1", "walk", lane="drill")  # the one drill slot, and nothing of Docker
    wait_for(lambda: w.up("walk"))
    w.job("eng2", "drill", "--docker", "--urgent", lane="drill")  # urgent, and still only waiting
    wait_for(lambda: (w.status()["docker"]["holder"] or {}).get("what") == "drill")
    w.job("eng3", "neo4j", "--docker")
    wait_for(lambda: w.up("neo4j"))
    assert not w.up("drill")
    w.end("walk")
    w.job("eng4", "later", "--docker")
    wait_for(lambda: w.why("later") != "")
    w.end("neo4j")
    wait_for(lambda: w.up("drill"))  # its slot is free again: urgent before the ordinary one
    assert not w.up("later")
    w.end("drill")
    wait_for(lambda: w.up("later"))
    w.end("later")


def test_the_release_keeps_the_turn_while_it_waits_for_a_slot(w):
    w.env["AGENT_JOBS_TEST_SLOTS"] = "1"
    (w.jobs / jobs.LINE_FILE).write_text(json.dumps({"at": time.time(), "cards": {CARD: {"team": "one"}}, "branches": {}, "members": {}}))  # fmt: skip
    (w.jobs / jobs.MARK_FILE).write_text(json.dumps({"one": {"card": CARD, "at": time.time()}}))
    w.job("eng1", "plain")
    wait_for(lambda: w.up("plain"))
    w.job("lead", "release", "--docker", "--card", CARD)
    wait_for(lambda: (w.status()["docker"]["holder"] or {}).get("what") == "release")
    w.job("eng2", "walk", "--docker", lane="drill")  # its slot is free: it waits all the same
    wait_for(lambda: w.why("walk").startswith("Docker is in use by lead"))
    assert not w.up("walk")
    w.end("plain")
    wait_for(lambda: w.up("release"))
    w.end("release")
    wait_for(lambda: w.up("walk"))
    w.end("walk")


def test_too_little_room_waits_and_says_so_until_there_is_room(w):
    w.docker.write_text("120")
    proc = w.job("eng1", "big", "--docker")
    wait_for(lambda: w.why("big").startswith("holding: Docker has 120 MB free, about 700 needed"))
    wait_for(lambda: not (w.jobs / "docker.holder").exists())  # not ours between two looks
    w.job("eng2", "plain")  # nobody else is held by it
    wait_for(lambda: w.up("plain"))
    assert not w.up("big")
    w.docker.write_text("900")
    wait_for(lambda: w.up("big"))
    w.end("big")
    assert "starting anyway" not in proc.communicate(timeout=20)[1]


def test_after_the_longest_wait_it_starts_anyway_and_says_so(w):
    w.docker.write_text("120")
    w.env["AGENT_JOBS_DOCKER_WAIT_S"] = "2"
    t0 = time.monotonic()
    proc = w.job("eng1", "big", "--docker")
    wait_for(lambda: w.up("big"))
    assert time.monotonic() - t0 >= 2
    w.end("big")
    assert "starting anyway: Docker has 120 MB free" in proc.communicate(timeout=20)[1]


def test_a_reading_that_cannot_be_had_holds_nobody(w):
    w.docker.write_text("no answer")
    w.job("eng1", "big", "--docker")
    wait_for(lambda: w.up("big"))
    w.end("big")


def test_a_job_folder_of_its_own_reads_no_real_docker(monkeypatch, tmp_path):
    monkeypatch.delenv("AGENT_JOBS_DOCKER_FREE_FILE", raising=False)
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path))
    monkeypatch.setattr(jobs, "_output", lambda _args: pytest.fail("the real Docker was asked"))
    assert jobs.docker_free_mb() is None


def test_the_free_memory_and_the_largest_containers_are_read(monkeypatch):
    monkeypatch.delenv("AGENT_JOBS_DOCKER_FREE_FILE", raising=False)
    monkeypatch.delenv("AGENT_JOBS_DIR", raising=False)
    free = "       total  used  free  shared  buff/cache  available\nMem:    1959   766   457       0         824       1193\n"
    stats = "small 9.5MiB / 768MiB\ndatabase 1.2GiB / 1.9GiB\nmiddle 264.1MiB / 768MiB\n"
    asked: list[str] = []

    def answer(args):
        asked.append(" ".join(args[1:]))
        return stats if args[1] == "stats" else "" if args[1] == "status" else free

    monkeypatch.setattr(jobs, "_output", answer)
    assert jobs.docker_free_mb() == 1193
    assert jobs._largest_containers() == "database 1.2GiB, middle 264.1MiB"
    monkeypatch.setattr(jobs, "_output", lambda _args: None)  # stopped: nothing further is asked
    assert jobs.docker_free_mb() is None and jobs._largest_containers() == ""


@pytest.mark.parametrize(
    ("command", "needs"),
    [
        (["make", "check"], True),
        (["/usr/bin/make", "-C", "x", "check"], True),
        (["bash", "-c", "cd ~/x && make check > /tmp/c.log 2>&1"], True),
        (["make", "handin"], False),
        (["uv", "run", "pytest", "-q"], False),
        (["bash", "-c", "echo make check"], False),
    ],
)
def test_a_full_check_needs_docker_without_the_word(command, needs):
    assert jobs._needs_docker(command) is needs


def test_a_job_inside_a_docker_job_does_not_wait_for_its_own_turn(w):
    inner = [sys.executable, str(JOBS), "test", "--docker", "--", "echo", "inner ran"]
    proc = w.start("eng1", "drill", "--docker", "--", *inner)
    out, err = proc.communicate(timeout=30)
    assert proc.returncode == 0 and "inner ran" in out, err


def test_the_oldest_wait_sees_who_waits_for_docker(w, monkeypatch):
    w.job("eng1", "first", "--docker")
    wait_for(lambda: w.up("first"))
    w.job("eng2", "second", "--docker")
    wait_for(lambda: w.why("second") != "")
    monkeypatch.setenv("AGENT_JOBS_DIR", str(w.jobs))
    got = jobs.oldest_wait()
    assert got is not None and got["who"] == "eng2" and got["why"].startswith("Docker is in use")
