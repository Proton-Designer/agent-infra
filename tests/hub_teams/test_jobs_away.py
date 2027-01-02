"""AWAY: a test that waits here may be run by another computer. Whatever that computer does, the job here starts when its turn comes."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from hub.machines.away import AwayJobs
from hub_teams import away, jobs

UV = """#!/bin/sh
[ "$1" = sync ] && exit 0
shift 2; [ "$1" = pytest ] && shift
echo "strict=$HUB_TESTS_STRICT token=${HUB_TOKEN:-none} here=$AGENT_JOBS_HERE $*" >> "$HOME/ran"
. ./behave
"""


def git(folder: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
    return subprocess.run(["git", "-C", str(folder), *who, *args], check=True, capture_output=True, text=True).stdout.strip()  # fmt: skip


def commit(work: Path, behave: str) -> str:
    (work / "behave").write_text(behave)
    git(work, "add", "-A")
    git(work, "commit", "-qm", "x", "--allow-empty")
    git(work, "push", "-q", "origin", "HEAD:main")
    git(work, "fetch", "-q", "origin")
    return git(work, "rev-parse", "HEAD")


@pytest.fixture
def host(tmp_path, monkeypatch):
    """A remote, the checkout somebody works in, the other computer's own clone, and a `uv` that does what ./behave says."""
    (tmp_path / "pressure").write_text("1")
    (tmp_path / "free").write_text("50")
    for name in (jobs.HELD, jobs.WORKERS, jobs.URGENT, jobs.RESULT_SESSION, jobs.SESSION, jobs.AWAY_HERE, "PYTEST_ADDOPTS"):  # fmt: skip
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "uv").write_text(UV)
    (tmp_path / "bin" / "uv").chmod(0o755)
    for name, value in {"AGENT_JOBS_DIR": str(tmp_path / "jobs"), "AGENT_JOBS_PRESSURE_FILE": str(tmp_path / "pressure"),
                        "AGENT_JOBS_FREE_FILE": str(tmp_path / "free"), "AGENT_TEAM_AGENT": "eng", "HOME": str(tmp_path),
                        "AGENT_JOBS_MIN_FREE_GB": "1", "AGENT_JOBS_AWAY_AFTER_S": "0", "HUB_TOKEN": "hunter2",
                        "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}.items():  # fmt: skip
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(jobs, "AWAY_LOOK_S", 0.0)
    # the other computer's job reads this test's memory and disk too: with the real ones it held while this machine was busy
    monkeypatch.setattr(away, "KEEP_ENV", (*away.KEEP_ENV, "AGENT_JOBS_PRESSURE_FILE", "AGENT_JOBS_FREE_FILE", "AGENT_JOBS_MIN_FREE_GB"))  # fmt: skip
    remote = tmp_path / "someone" / "thing.git"
    remote.parent.mkdir()
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    (work / "tests").mkdir()
    (work / "tests" / "test_a.py").write_text("def test_a(): pass\n")
    (work / "tests" / "test_mac.py").write_text("@pytest.mark.macos\ndef test_a(): pass\n")
    (work / "tests" / "test_page.py").write_text("pytestmark = [pytest.mark.serial]\n")
    (work / "tests" / "test_graph.py").write_text("import testcontainers\n")
    (work / "tests" / "more").mkdir()
    (work / "tests" / "more" / "test_b.py").write_text("from tests import docker_env\n")
    commit(work, "echo '3 passed'; exit 0\n")
    other = tmp_path / "agent-infra-jobs"
    subprocess.run(["git", "clone", "-q", str(remote), str(other)], check=True)
    (other / ".git" / away.MARK).touch()
    monkeypatch.chdir(work)
    return tmp_path


RUN = ["uv", "run", "pytest", "-q", "tests/test_a.py"]


@pytest.mark.parametrize(
    "command,args",
    [
        (RUN, ["-q", "tests/test_a.py"]),
        (["uv", "run", "--directory", "/x", "--frozen", "pytest", "tests/a/test_b.py::test_c[x-1]"], ["tests/a/test_b.py::test_c[x-1]"]),
        ([".venv/bin/python", "-m", "pytest", "-n", "4", "-p", "no:cacheprovider", "-k", "a and not b", "tests/a"],
         ["-p", "no:cacheprovider", "-k", "a and not b", "tests/a"]),
        (["pytest", "--timeout=60", "tests/test_a.py"], ["--timeout=60", "tests/test_a.py"]),
        (["uv", "run", "pytest", "-q"], []),
        (["uv", "run", "pytest", "tests"], []),
        (["uv", "run", "pytest", "tests/../../x.py"], []),
        (["uv", "run", "pytest", "/etc/test_a.py"], []),
        (["uv", "run", "pytest", "-p", "evil", "tests/test_a.py"], []),
        (["uv", "run", "pytest", "--basetemp=/x", "tests/test_a.py"], []),
        (["uv", "run", "pytest", "-k", "__import__('os')", "tests/test_a.py"], []),
        (["uv", "run", "--with", "x", "pytest", "tests/test_a.py"], []),
        (["sh", "-c", "uv run pytest tests/test_a.py > out"], []),
        (["make", "check"], []),
        (["scripts/prod.sh", "deploy"], []),
        ([], []),
    ],
)  # fmt: skip
def test_what_may_go_is_a_short_list(command, args):
    got, why = jobs.away_args(command)
    assert got == args and bool(why) == (not args)
    if got:  # the other computer asks again and gets the same
        assert jobs.away_args(["pytest", *got]) == (got, "")


def entry(**more) -> dict:
    return {"lane": "test", "since": jobs.clock(), **jobs._where(RUN), **more}


def test_a_pushed_clean_checkout_may_go_and_nothing_else(host, monkeypatch):
    work = host / "work"
    job, why = jobs._may_go(RUN, entry(), False)
    assert why == "" and job == {
        "repo": "someone/thing", "commit": git(work, "rev-parse", "HEAD"), "args": ["-q", "tests/test_a.py"],
    }  # fmt: skip

    def stays(command=RUN, docker=False, **more) -> str:
        got, reason = jobs._may_go(command, entry(**more), docker)
        assert got == {}
        return reason

    assert "plain" in stays(docker=True) and "plain" in stays(lane="build")
    assert "macOS" in stays(["pytest", "tests/test_mac.py"])
    assert "serial" in stays(["pytest", "tests/test_page.py"])
    assert "Docker" in stays(["pytest", "tests/test_graph.py"])
    assert "Docker" in stays(
        ["pytest", "tests/test_a.py", "tests/more"]
    )  # one in a folder is enough
    assert "no such" in stays(["pytest", "tests/test_gone.py"])
    for name, value in ((jobs.AWAY_HERE, "1"), ("PYTEST_ADDOPTS", "-k x")):
        monkeypatch.setenv(name, value)
        assert "is set" in stays()
        monkeypatch.delenv(name)
    monkeypatch.setattr(jobs, "_released", lambda e: True)
    assert "release" in stays()
    monkeypatch.undo()
    monkeypatch.chdir(work)
    monkeypatch.setenv("AGENT_JOBS_DIR", str(host / "jobs"))
    (work / "new").touch()
    assert "not committed" in stays()
    git(work, "add", "-A")
    git(work, "commit", "-qm", "only here")
    assert "not pushed" in stays()
    monkeypatch.chdir(work / "tests")
    assert "top" in stays()


def setting(mode: str) -> None:
    assert jobs.main(["away", mode, *(["workbench"] if mode != "off" else [])]) == 0


def waiting_job(out: list, command=RUN) -> threading.Thread:
    """`agent-job test -- command` with the signals left alone (they belong to the main thread)."""
    t = threading.Thread(target=lambda: out.append(jobs.run("test", command)), daemon=True)
    t.start()
    return t


@pytest.fixture
def full(host, monkeypatch):
    """Every slot here is taken, until the test lets one go."""
    monkeypatch.setattr(jobs.signal, "signal", lambda *a: None)
    monkeypatch.setattr(jobs, "_static_first", lambda c: 0)
    fds = []
    for name in [*jobs.slot_names(jobs.HEAVY), jobs.SHORT]:
        fd = os.open(jobs.state_dir() / f"{name}.lock", os.O_RDWR | os.O_CREAT)
        fcntl.flock(fd, fcntl.LOCK_EX)
        fds.append(fd)

    def free() -> None:
        while fds:
            os.close(fds.pop())

    yield free
    free()


def until(what, seconds: float = 20.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if got := what():
            return got
        time.sleep(0.05)
    raise AssertionError("it did not happen")


def offers() -> list[Path]:
    return [p for p in (jobs.state_dir() / jobs.AWAY_DIR).glob("*") if p.exists()]


def door() -> list[dict]:
    path = jobs.state_dir() / "door.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    return [r for r in rows if "could" in r]


def ran(host) -> list[str]:
    return (host / "ran").read_text().splitlines() if (host / "ran").exists() else []


class Two:
    """This machine's supervisor and the other's, with the hub between them."""

    def __init__(self, host: Path, monkeypatch) -> None:
        self.box, self.up = AwayJobs(), True
        self.here = away.Carrier(self.call("mini"), away.Taker(host / "nothing"))
        self.there = away.Carrier(self.call("workbench"), away.Taker(host / "agent-infra-jobs"))
        self.taker = self.there.taker

    def call(self, name: str):
        def post(body: dict) -> dict:
            if not self.up:
                raise OSError("no hub")
            offered = body.get("offers") if name == "mini" else []
            out = {"offers": self.box.offer(name, offered or [])}
            if t := body.get("taker"):
                out |= self.box.take(name, t["running"], t["done"], t["ready"])
            return out

        return post

    def turn(self, there: bool = True) -> None:
        self.here.round()
        if there:
            self.there.round()


@pytest.fixture
def two(host, monkeypatch):
    return Two(host, monkeypatch)


def test_off_is_the_default_and_leaves_no_trace(full, host):
    out: list = []
    t = waiting_job(out)
    time.sleep(1.2)
    assert jobs.away_setting() == ("off", "") and offers() == [] and door() == []
    full()
    t.join(20)
    assert out == [0] and len(ran(host)) == 1


def test_practice_says_what_it_would_do_and_offers_nothing(full, host, capsys):
    setting("practice")
    out: list = []
    t = waiting_job(out)
    [row] = until(door)
    assert (row["away"], row["could"], row["why_not"]) == ("workbench", True, None)
    assert offers() == []
    full()
    t.join(20)
    assert out == [0] and len(ran(host)) == 1 and len(door()) == 1
    capsys.readouterr()
    assert jobs.main(["away"]) == 0
    assert "waited long enough: 1, could go: 1" in capsys.readouterr().out


def test_green_there_ends_the_wait_here(full, host, two, capfd):
    setting("on")
    out: list = []
    t = waiting_job(out)
    until(offers)
    until(lambda: two.turn() or not t.is_alive())
    assert out == [0]
    [line] = ran(host)  # once, there: strict, without the hub token, and not passed on
    assert line == "strict=1 token=none here=1 -q tests/test_a.py"
    said = capfd.readouterr()
    assert "3 passed" in said.out and "green on workbench" in said.err
    assert offers() == [] and not list((host / "jobs" / "short.queue").iterdir())


def test_the_place_for_short_jobs_comes_first(host, monkeypatch, two):
    """The test slots are full, the short place is free: a short job starts there at once and nobody else is asked."""
    monkeypatch.setattr(jobs.signal, "signal", lambda *a: None)
    setting("on")
    fds = [os.open(jobs.state_dir() / f"{n}.lock", os.O_RDWR | os.O_CREAT) for n in jobs.slot_names(jobs.HEAVY)]  # fmt: skip
    for fd in fds:
        fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert jobs._is_short(RUN) and jobs.run("test", RUN) == 0
        assert len(ran(host)) == 1 and "here= " in ran(host)[0] and door() == [] and offers() == []
        # a folder is not short: it waits in the test line, and is offered
        (host / "work" / "tests" / "plain").mkdir()
        (host / "work" / "tests" / "plain" / "test_c.py").write_text("def test_c(): pass\n")
        commit(host / "work", "echo '3 passed'; exit 0\n")
        out: list = []
        t = waiting_job(out, ["uv", "run", "pytest", "-q", "tests/plain"])
        until(offers)
        assert len(list((host / "jobs" / "heavy.queue").iterdir())) == 1
        until(lambda: two.turn() or not t.is_alive())
        assert out == [0] and "here=1 " in ran(host)[1] and len(ran(host)) == 2
    finally:
        for fd in fds:
            os.close(fd)


def test_a_red_there_is_not_believed(full, host, two, capfd):
    commit(host / "work", '[ "$AGENT_JOBS_HERE" = 1 ] && { echo "FAILED tests/test_a.py::x"; exit 1; }; exit 0\n')  # fmt: skip
    setting("on")
    out: list = []
    t = waiting_job(out)
    until(offers)
    until(lambda: two.turn() or "not green on workbench (FAILED tests/test_a.py::x)" in capfd.readouterr().err)  # fmt: skip
    assert t.is_alive() and offers() == []
    full()
    t.join(20)
    assert out == [0] and len(ran(host)) == 2


@pytest.mark.parametrize("how", ["asleep", "no hub", "no supervisor", "slow"])
def test_its_turn_here_never_waits_for_the_other_computer(full, host, two, how):
    """Dead, asleep or slow: the job starts here when a slot is free, and the other is told to stop."""
    commit(
        host / "work", '[ "$AGENT_JOBS_HERE" = 1 ] && { sleep 60; touch "$HOME/late"; }; exit 0\n'
    )
    setting("on")
    out: list = []
    t = waiting_job(out)
    until(offers)
    two.up = how != "no hub"
    if how == "slow":
        until(lambda: two.turn() or len(ran(host)) == 1)
    elif how == "asleep":
        two.turn(there=False)
    elif how == "no hub":
        with pytest.raises(OSError):
            two.turn()
    began = time.monotonic()
    full()
    t.join(20)
    assert out == [0] and time.monotonic() - began < 10 and offers() == []
    if how == "slow":
        until(lambda: two.turn() or not two.taker.running)
        until(lambda: not two.taker._child)
    assert not (host / "late").exists()


def test_a_checkout_that_changed_meanwhile_is_tested_here(full, host, two, capfd):
    setting("on")
    out: list = []
    t = waiting_job(out)
    until(offers)
    (host / "work" / "tests" / "test_a.py").write_text("def test_a(): assert 0\n")
    until(lambda: two.turn() or "changed since" in capfd.readouterr().err)
    assert t.is_alive()
    full()
    t.join(20)
    assert out == [0] and len(ran(host)) == 2


def test_switched_off_while_it_waits_takes_the_offer_back(full, host, two):
    setting("on")
    out: list = []
    t = waiting_job(out)
    until(offers)
    setting("off")
    until(lambda: not offers())
    assert t.is_alive()
    full()
    t.join(20)
    assert out == [0]


def test_the_offer_of_a_job_that_died_goes(host):
    folder = jobs.state_dir() / jobs.AWAY_DIR
    folder.mkdir()
    for name, age in (("a" * 32, 0), ("b" * 32, jobs.AWAY_STALE_S + 5)):
        for end in (".json", ".answer"):
            (folder / f"{name}{end}").write_text(json.dumps({"id": name}))
            os.utime(folder / f"{name}{end}", (time.time() - age, time.time() - age))
    assert [o["id"] for o in away.waiting_offers(time.time())] == ["a" * 32]
    assert sorted(p.name[0] for p in offers()) == ["a", "a"]
    away.keep_answers({"c" * 32: {"state": "done", "rc": 0}, "../x": {"state": "done"}})
    assert len(offers()) == 2


def taken(host, **more) -> dict:
    """What the other computer answers to one job."""
    taker = away.Taker(host / "agent-infra-jobs")
    sha = git(host / "work", "rev-parse", "HEAD")
    job = {"id": "a" * 32, "repo": "someone/thing", "commit": sha, "args": ["tests/test_a.py"]}
    taker.start({**job, **more})
    return until(lambda: taker.done)


def test_the_other_computer_checks_for_itself(host):
    assert taken(host)["rc"] == 0
    (host / "ran").unlink()
    git(host / "work", "commit", "-qm", "only here", "--allow-empty")
    for bad, why in (
        ({"commit": git(host / "work", "rev-parse", "HEAD")}, "failed there"),
        ({"commit": "main"}, "not a job"),
        ({"repo": "someone/else"}, "another repository"),
        ({"args": ["-p", "evil", "tests/test_a.py"]}, "arguments"),
        ({"args": ["tests/test_a.py", "; rm"]}, "arguments"),
    ):
        got = taken(host, **{"commit": git(host / "work", "rev-parse", "origin/main"), **bad})
        assert got["rc"] == -1 and why in got["why"], (bad, got)
    (host / "agent-infra-jobs" / "left").touch()
    assert (
        "has changes" in taken(host, commit=git(host / "work", "rev-parse", "origin/main"))["why"]
    )
    assert ran(host) == []


def test_green_with_tests_left_out_is_not_green(host):
    """The words are those of tests/platform_rules.py, which a run on Linux ends with."""
    rules = (Path(__file__).parents[1] / "platform_rules.py").read_text()
    assert f"macOS only, {away.LEFT_OUT} " in rules
    commit(
        host / "work",
        f"echo 'macOS only, {away.LEFT_OUT} linux (1): run these on the Mini'; exit 0\n",
    )
    got = taken(host)
    assert got["rc"] == -1 and "not every test" in got["why"]


def test_a_computer_without_the_checkout_takes_nothing(host):
    (host / "agent-infra-jobs" / ".git" / away.MARK).unlink()
    asked: list = []
    c = away.Carrier(lambda body: asked.append(body) or {}, away.Taker(host / "agent-infra-jobs"))
    assert c.round() == away.IDLE_S and asked == []
