"""SHORT-LANE: a short test job has a place of its own beside the test slots, also while memory is at "warn", and is ended when
it turns out not to be short."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hub_teams import jobs
from tests.hub_teams.test_jobs import env, job, lines, swap, wait  # noqa: F401

PASSES = "def test_a():\n    pass\n"


def short(env, name: str, secs: int = 30):  # noqa: F811
    log = env.dir / "log"
    code = f"echo start-{name} >> {log}; sleep {secs}; echo end-{name} >> {log}"
    return env.start("test", "--short", "--what", name, "--", "/bin/sh", "-c", code)


def waits(env, pool: str = "short") -> list[str]:  # noqa: F811
    return [str(q.get("why")) for q in env.status()[pool]["queued"]]


def test_it_runs_beside_full_slots_at_warn_and_one_at_a_time(env):  # noqa: F811
    env.env["AGENT_JOBS_TEST_SLOTS"] = "2"
    job(env, "test", "t1")
    job(env, "test", "t2")
    assert wait(lambda: len(env.status()["heavy"]["slots"]) == 2)
    env.pressure.write_text("2")
    first = short(env, "s1")
    assert wait(lambda: "start-s1" in lines(env))
    second = short(env, "s2", 0)
    assert wait(lambda: waits(env) == ["waiting: no free slot"])
    time.sleep(1.5)
    assert "start-s2" not in lines(env)
    first.terminate()
    assert second.wait(15) == 0


@pytest.mark.parametrize("held", ["critical", "disk"])
def test_it_waits_at_critical_and_under_the_disk_floor(env, held):  # noqa: F811
    if held == "critical":
        env.pressure.write_text("4")
    else:
        (env.dir / "disk").write_text("3")
        env.env.update(AGENT_JOBS_DISK_FILE=str(env.dir / "disk"), AGENT_JOBS_MIN_FREE_GB="10")
    p = short(env, "s", 0)
    assert wait(lambda: any(w.startswith("holding: ") for w in waits(env)))
    assert lines(env) == []
    swap(env.pressure, "1") if held == "critical" else swap(env.dir / "disk", "40")
    assert p.wait(15) == 0


def test_it_passes_an_ordinary_run_and_never_an_urgent_full_check(env):  # noqa: F811
    env.pressure.write_text("2")
    env.start("test", "--urgent", "--what", "one urgent file", "--", "/usr/bin/true")
    assert wait(lambda: waits(env, "heavy") == ["holding: memory pressure is warn"])
    assert short(env, "before", 0).wait(15) == 0  # urgent, but no full check
    (env.dir / "Makefile").write_text("check:\n\ttrue\n")
    (env.dir / "docker-free").write_text("2000")
    env.env["AGENT_JOBS_DOCKER_FREE_FILE"] = str(env.dir / "docker-free")
    check = env.start("test", "--urgent", "--what", "release", "--", "sh", "-c", f"cd {env.dir} && make check")  # fmt: skip
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 2, 25)
    after = short(env, "after", 0)
    assert wait(lambda: waits(env) == ["waiting: a full check goes first"])
    time.sleep(1)
    assert "start-after" not in lines(env)
    swap(env.pressure, "1")
    assert check.wait(30) == 0 and after.wait(15) == 0


def test_an_ordinary_full_check_is_not_passed_for_ever(env):  # noqa: F811
    def ticket(**entry) -> None:
        """Another copy's waiting job: its ticket is held by this process."""
        queue = env.dir / "jobs" / "heavy.queue"
        queue.mkdir(parents=True, exist_ok=True)
        for old in queue.iterdir():
            old.unlink()
        me = {"who": "x", "what": "x", "lane": "test", "pid": os.getpid(), "order": jobs.ORDER}
        held.append(jobs._make_ticket(queue / f"{int(time.time() * 1e9):020d}.{os.getpid()}", me | entry))  # fmt: skip

    held: list[int] = []
    env.pressure.write_text("2")
    try:
        for entry, goes in (
            ({"check": True, "since": time.time() - 600}, True),
            ({"check": True, "since": time.time() - 1300}, False),
            ({"long": True, "urgent": True, "since": time.time()}, False),  # an older copy's
            ({"long": True, "since": time.time() - 1300}, True),
        ):
            ticket(**entry)
            p = short(env, "s", 0)
            if goes:
                assert p.wait(15) == 0, entry
            else:
                assert wait(lambda: waits(env) == ["waiting: a full check goes first"]), entry
                p.terminate()
                p.wait(10)
    finally:
        for fd in held:
            os.close(fd)


def test_a_command_that_needs_docker_is_never_short(env):  # noqa: F811
    (env.dir / "Makefile").write_text("check:\n\ttrue\n")
    (env.dir / "docker-free").write_text("2000")
    env.env["AGENT_JOBS_DOCKER_FREE_FILE"] = str(env.dir / "docker-free")
    env.pressure.write_text("2")
    env.start("test", "--short", "--", "sh", "-c", f"cd {env.dir} && make check")
    assert wait(lambda: waits(env, "heavy") == ["holding: memory pressure is warn"], 30)
    assert waits(env) == []


def test_one_that_runs_too_long_or_holds_too_much_is_ended_and_told(env):  # noqa: F811
    env.env["AGENT_JOBS_SHORT_LIMIT_S"] = "1"
    p = short(env, "long")
    out = p.communicate(timeout=30)
    assert p.returncode == 124 and "it ran 1 s: not short, run it normally" in "".join(map(str, out))  # fmt: skip
    env.env.update(AGENT_JOBS_SHORT_LIMIT_S="60", AGENT_JOBS_SHORT_MB="80")
    hog = "import os, time; x = os.urandom(200 << 20); time.sleep(50)"
    p = env.start("test", "--short", "--", sys.executable, "-c", hog)
    out = p.communicate(timeout=40)
    assert p.returncode == 124 and "MB (at most 80): not short" in "".join(map(str, out))


def test_a_run_of_one_named_file_goes_there_by_itself_and_not_again_once_it_was_too_long(env):  # noqa: F811
    env.env["AGENT_JOBS_TEST_SLOTS"] = "1"
    job(env, "test", "t1")
    assert wait(lambda: env.status()["heavy"]["slots"])
    (env.dir / "test_one.py").write_text(PASSES)
    (env.dir / "test_slow.py").write_text("import time\n\n\ndef test_a():\n    time.sleep(30)\n")
    run = ["test", "--", sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    assert env.start(*run, str(env.dir / "test_one.py")).wait(30) == 0  # the test slot is taken
    env.env["AGENT_JOBS_SHORT_LIMIT_S"] = "2"
    assert env.start(*run, str(env.dir / "test_slow.py")).wait(30) == 124
    env.start(*run, str(env.dir / "test_slow.py"))
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    monkeypatch.chdir(tmp_path)
    (tmp_path / "tests" / "sub").mkdir(parents=True)
    for n in "abcd":
        (tmp_path / "tests" / f"test_{n}.py").write_text(PASSES)
    (tmp_path / "tests" / "test_walk.py").write_text(
        "from tests.console." + "browser_page import page\n"
    )
    (tmp_path / "tests" / "test_db.py").write_text("import testcontainers\n")
    return tmp_path


@pytest.mark.parametrize(
    "line,is_short",
    [
        ("pytest -q tests/test_a.py", True),
        ("uv run pytest -q -p no:cacheprovider tests/test_a.py -k waits_for", True),
        ("uv run --frozen --with x pytest tests/test_a.py::test_a tests/test_b.py tests/test_c.py", True),
        (".venv/bin/python -m pytest -x tests/test_a.py --timeout 120", True),
        ("env A=1 uv run pytest tests/test_a.py", True),
        ("sh -c 'S=/x; cd {repo} && A=1 uv run pytest -q tests/test_a.py > out.txt 2>&1; echo $?'", True),
        ("bash -c 'uv run pytest tests/test_a.py tests/test_b.py; uv run pytest tests/test_c.py | tail -5'", True),
        ("bash -c 'uv run pytest tests/test_a.py tests/test_b.py; uv run pytest tests/test_c.py tests/test_d.py'", False),
        ("pytest tests/test_a.py tests/test_b.py tests/test_c.py tests/test_d.py", False),
        ("pytest -q", False),
        ("pytest tests", False),
        ("pytest tests/sub tests/test_a.py", False),
        ("pytest -n 4 tests/test_a.py", False),
        ("pytest -nauto tests/test_a.py", False),
        ("pytest tests/test_walk.py", False),
        ("pytest tests/test_db.py", False),
        ("pytest tests/test_gone.py", False),
        ("bash -c 'make check; pytest tests/test_a.py'", False),
        ("bash -c 'for i in 1 2 3; do pytest tests/test_a.py; done'", False),
        ("bash run.sh tests/test_a.py", False),
        ("make check", False),
        ("python tests/test_a.py", False),
    ],
)  # fmt: skip
def test_what_counts_as_short(repo, line, is_short):
    import shlex

    assert jobs._is_short(shlex.split(line.format(repo=repo))) is is_short


@pytest.mark.parametrize(
    "line",
    [
        "from tests.sub.test_graph_live import connection, g",
        "from tests.sub import test_graph_live",
        "from tests.sub import (\n    helper,\n    test_graph_live,\n)",
        "import tests.sub.test_graph_live",
        "from tests.sub.starts import db",
        "from .test_db import db",
    ],
)
def test_a_database_started_by_a_file_it_imports_from_counts(repo, line):
    (repo / "tests" / "sub" / "test_graph_live.py").write_text("x = 1\n")
    (repo / "tests" / "sub" / "helper.py").write_text("x = 1\n")
    (repo / "tests" / "sub" / "starts.py").write_text("import testcontainers\n")
    test = repo / "tests" / "test_a.py"
    test.write_text("from tests.sub.helper import x\n" + PASSES)
    assert jobs._is_short(["pytest", "tests/test_a.py"])
    test.write_text(f"{line}\n{PASSES}")
    assert not jobs._is_short(["pytest", "tests/test_a.py"])


def test_our_own_live_tests_are_not_short(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path))
    monkeypatch.chdir(Path(jobs.__file__).resolve().parents[1])
    for name in ("brain/test_graph_live", "brain/test_scope_live", "brain/test_mcp_reader_live"):
        assert not jobs._is_short(["pytest", f"tests/{name}.py"]), name
    assert jobs._is_short(["pytest", "tests/hub_teams/test_history.py"])


def test_a_conftest_that_can_start_containers_keeps_its_tests_out(repo):
    conftest = repo / "tests" / "conftest.py"
    conftest.write_text("# testcontainers reads DOCKER_HOST\n")
    assert jobs._is_short(["pytest", "tests/test_a.py"])
    conftest.write_text("from testcontainers.neo4j import Neo4jContainer\n")
    assert not jobs._is_short(["pytest", "tests/test_a.py"])


def test_what_took_long_last_time_is_not_short(repo):
    command = ["pytest", "tests/test_a.py"]
    jobs._remember_length(command, 100)
    assert jobs._is_short(command)
    jobs._remember_length(command, 150)
    assert not jobs._is_short(command)
    assert json.loads((jobs.state_dir() / "lengths.json").read_text())


# ---------------------------------------------------------------- `make handin`: short, but not small
def handin(env, *more: str, jobs_file: Path | None = None, secs: float = 0):  # noqa: F811
    """A hand-in check while another job has the only test slot; `more` is its command when it is not plain `make handin`."""
    log = env.dir / "log"
    (env.dir / "Makefile").write_text(f"handin:\n\t@echo start-handin >> {log}; sleep {secs}; echo end-handin >> {log}\n")  # fmt: skip
    command = more or ("make", "-C", str(env.dir), "handin")
    return subprocess.Popen([sys.executable, str(jobs_file or jobs.__file__), "test", "--", *command], env=env.env)  # fmt: skip


def needs(env, mb: int) -> None:  # noqa: F811
    (env.dir / "jobs").mkdir(exist_ok=True)
    (env.dir / "jobs" / "kind-peaks.json").write_text(json.dumps({"make handin": [mb // 2, mb]}))


def taken(env):  # noqa: F811
    long = job(env, "test", "long")
    assert wait(lambda: "start-long" in lines(env))
    return long


@pytest.mark.parametrize("wrapped", [False, True])
def test_a_hand_in_check_goes_beside_full_test_slots_when_there_is_room(env, wrapped):  # noqa: F811
    needs(env, jobs._total_mb() // 4)  # 80% is free
    taken(env)
    out = env.dir / "out"
    p = handin(env, *(("bash", "-c", f"cd {env.dir} && make handin > {out} 2>&1") if wrapped else ()))  # fmt: skip
    try:
        assert p.wait(15) == 0 and lines(env)[-1] == "end-handin" and "end-long" not in lines(env)
        assert env.status()["short"]["slots"] == []
    finally:
        p.kill()


def starts_at_warn(env, jobs_file: Path | None = None) -> bool:  # noqa: F811
    needs(env, 1)
    env.pressure.write_text("2")
    p = handin(env, jobs_file=jobs_file)
    try:
        started = wait(lambda: "start-handin" in lines(env), 4)
        if not started:
            (q,) = env.status()["heavy"]["queued"]
            assert q["why"] == "holding: memory pressure is warn"
            swap(env.pressure, "1")  # it did not lose its place
            assert p.wait(15) == 0
        return started
    finally:
        p.kill()


def test_a_hand_in_check_does_not_start_while_memory_is_at_warn(env):  # noqa: F811
    assert not starts_at_warn(env)


def test_planted_a_hand_in_check_that_ignores_warn_is_caught(env):  # noqa: F811
    text = Path(jobs.__file__).read_text()
    look = "if memory_pressure() != 1 or low_disk()"
    assert text.count(look) == 1
    planted = env.dir / "planted.py"
    planted.write_text(text.replace(look, "if low_disk()"))
    assert starts_at_warn(env, planted)


@pytest.mark.parametrize("why", ["peak", "critical", "disk", "short one waits", "full check"])
def test_without_room_it_keeps_its_place_in_the_test_line(env, why):  # noqa: F811
    needs(env, 1 if why != "peak" else jobs._total_mb() * 9 // 10)
    holds = taken(env)
    others = []
    if why == "critical":
        env.pressure.write_text("4")
    elif why == "disk":
        (env.dir / "disk").write_text("3")
        env.env.update(AGENT_JOBS_DISK_FILE=str(env.dir / "disk"), AGENT_JOBS_MIN_FREE_GB="10")
    elif why == "short one waits":
        others = [short(env, "s1"), short(env, "s2")]
        assert wait(lambda: waits(env) == ["waiting: no free slot"])
    elif why == "full check":
        (env.dir / "check").mkdir()
        (env.dir / "check" / "Makefile").write_text("check:\n\t@true\n")
        check = f"cd {env.dir / 'check'} && make check"  # named outright, this repository's own `make static` ran first
        others = [env.start("test", "--urgent", "--", "sh", "-c", check)]
        assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    p = handin(env)
    try:
        assert wait(lambda: any("handin" in q["what"] for q in env.status()["heavy"]["queued"]))
        later = job(env, "test", "later", secs=0)
        time.sleep(2.5)
        assert "start-handin" not in lines(env)
        for o in others:
            o.terminate()
        env.pressure.write_text("1")
        (env.dir / "disk").write_text("40")
        if why == "peak":
            holds.terminate()  # the test slot is free: there it starts as before, and before the one that came later
        assert p.wait(20) == 0
        if why == "peak":
            assert later.wait(15) == 0
            assert lines(env).index("end-handin") < lines(env).index("start-later")
    finally:
        p.kill()


@pytest.mark.parametrize(
    "command",
    [
        ["make", "check"],
        ["make", "static"],
        ["make", "handin", "screens"],
        ["make", "WORKERS=12", "handin"],
        ["bash", "-c", "make handin; make check"],
        ["bash", "-c", "WORKERS=12 make handin"],
        ["bash", "-c", "uv run pytest tests/a.py; make handin"],
        ["bash", "-c", "echo make handin"],
    ],
)
def test_no_other_target_and_nothing_beside_it_counts_as_a_hand_in_check(command):
    assert not jobs._is_handin(command)
    assert jobs._is_handin(["make", "handin"])
