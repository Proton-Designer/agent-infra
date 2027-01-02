"""TASK-214: lanes (one heavy job at a time, deploy never behind it), first come first served, stale holders and tickets, the memory
hold, signals; the never-block rule reaches every delivery channel; the long-foreground-command detector."""

from __future__ import annotations

import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hub_teams import blocked, charter, jobs, launcher

JOBS = Path(jobs.__file__)


def swap(path: Path, text: str) -> None:
    """Change a file that a running job reads: in one step. write_text empties it first, and a job that looks just then reads
    "no level known", which holds nothing: it ran, and never said what the test waited for."""
    new = path.with_name(path.name + ".new")
    new.write_text(text)
    os.replace(new, path)


@pytest.fixture
def env(tmp_path):
    p = tmp_path / "pressure"
    p.write_text("1")
    free = tmp_path / "free"
    free.write_text("80")
    e = {
        **os.environ,
        "AGENT_JOBS_DIR": str(tmp_path / "jobs"),
        "AGENT_JOBS_PRESSURE_FILE": str(p),
        "AGENT_JOBS_FREE_FILE": str(free),
        "AGENT_JOBS_TEST_SLOTS": "1",  # the lane-order tests are about one slot; the pool has its own tests
        "AGENT_TEAM_AGENT": "eng",
    }
    e.pop(jobs.HELD, None)  # this suite itself usually runs inside a job
    e.pop(jobs.WORKERS, None)  # ...which hands its own worker count to the jobs started here
    e.pop(jobs.URGENT, None)
    e.pop(
        "CLAUDE_CODE_SESSION_ID", None
    )  # and often inside Claude Code: leave no results in the real session folder
    procs: list[subprocess.Popen] = []

    def start(*args: str, who: str = "eng") -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, str(JOBS), *args],
            env={**e, "AGENT_TEAM_AGENT": who},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        procs.append(proc)
        return proc

    def status() -> dict:
        r = subprocess.run(
            [sys.executable, str(JOBS), "status", "--json"],
            env=e,
            capture_output=True,
            text=True,
            timeout=20,
        )
        return json.loads(r.stdout)

    yield type(
        "E",
        (),
        {
            "start": staticmethod(start),
            "status": staticmethod(status),
            "dir": tmp_path,
            "pressure": p,
            "free": free,
            "env": e,
        },
    )
    for proc in procs:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(10)


def wait(cond, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def job(env, lane, name, who="eng", secs=30):
    """A job that appends its start and end to a shared log."""
    log = env.dir / "log"
    code = f"echo start-{name} >> {log}; sleep {secs}; echo end-{name} >> {log}"
    return env.start(lane, "--what", name, "--", "/bin/sh", "-c", code, who=who)


def lines(env) -> list[str]:
    p = env.dir / "log"
    return p.read_text().split() if p.exists() else []


def test_a_long_test_job_never_delays_a_deploy_and_heavy_jobs_run_one_at_a_time_in_order(env):
    first = job(env, "test", "suite", who="eng1")
    assert wait(lambda: lines(env) == ["start-suite"])
    second = job(env, "build", "build", secs=0)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    third = job(env, "test", "later", secs=0)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 2)
    deploy = job(env, "deploy", "deploy", secs=0)
    assert deploy.wait(15) == 0  # while the suite still holds the test lane
    assert lines(env) == ["start-suite", "start-deploy", "end-deploy"]
    s = env.status()
    assert s["heavy"]["running"]["who"] == "eng1" and s["heavy"]["running"]["what"] == "suite"
    assert [q["what"] for q in s["heavy"]["queued"]] == ["build", "later"] and s["deploy"][
        "running"
    ] is None
    first.terminate()
    assert second.wait(15) == 0 and third.wait(15) == 0
    assert lines(env)[3:] == [
        "start-build",
        "end-build",
        "start-later",
        "end-later",
    ]  # first come, first served
    assert "waiting" in second.stderr.read()


def test_a_second_deploy_waits_for_the_first(env):
    a = job(env, "deploy", "a", secs=1)
    assert wait(lambda: lines(env) == ["start-a"])
    b = job(env, "deploy", "b", secs=0)
    assert a.wait(15) == 0 and b.wait(15) == 0
    assert lines(env) == ["start-a", "end-a", "start-b", "end-b"]


def test_a_dead_holder_and_dead_tickets_free_the_lane_by_themselves(env):
    first = job(env, "test", "crash")
    assert wait(lambda: lines(env) == ["start-crash"])
    waiting = job(env, "test", "gone", secs=0)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    os.kill(waiting.pid, signal.SIGKILL)
    waiting.wait(10)
    os.kill(first.pid, signal.SIGKILL)  # no cleanup runs: the note stays, the lock does not
    first.wait(10)
    s = env.status()
    assert (
        s["heavy"]["running"] is None and s["heavy"]["queued"] == [] and s["heavy"]["slots"] == []
    )
    assert job(env, "test", "next", secs=0).wait(15) == 0


def test_stopping_a_job_stops_what_it_started_and_the_exit_code_is_the_commands(env):
    p = job(env, "test", "child")
    assert wait(lambda: lines(env) == ["start-child"])
    p.send_signal(signal.SIGTERM)
    assert p.wait(15) == 128 + signal.SIGTERM
    time.sleep(0.3)
    assert lines(env) == ["start-child"]  # the sleep and the echo after it were stopped with it
    assert env.start("deploy", "--", "/bin/sh", "-c", "exit 7").wait(15) == 7
    assert env.start("test", "--", "/no/such/command").wait(15) == 127
    assert env.start("nonsense", "--", "true").wait(15) == 2 and env.start("test").wait(15) == 2


def test_heavy_jobs_hold_while_memory_pressure_is_high_and_a_deploy_does_not(env):
    env.pressure.write_text("2")
    p = job(env, "test", "held", secs=0)
    said: list[str] = []  # read as it comes: on a busy machine the job may look at the level late
    reader = threading.Thread(target=lambda: said.extend(iter(p.stderr.readline, "")), daemon=True)
    reader.start()
    assert wait(lambda: "holding: memory pressure is warn" in "".join(said))
    assert not wait(lambda: lines(env), timeout=1.5)
    assert job(env, "deploy", "urgent", secs=0).wait(15) == 0
    swap(env.pressure, "4")
    assert wait(lambda: "critical" in "".join(said))
    assert lines(env) == ["start-urgent", "end-urgent"]  # still held
    swap(env.pressure, "1")
    assert p.wait(15) == 0
    assert lines(env) == ["start-urgent", "end-urgent", "start-held", "end-held"]


def test_the_rule_reaches_the_charter_the_brief_the_channel_and_the_launcher(tmp_path):
    from hub_channel import server
    from hub_teams.spec import parse_spec

    d = {"slug": "kg2", "name": "KG", "kind": "claude_code", "host": "mini", "home_dir": str(tmp_path), "mode": "managed",
         "tmux_session": "", "purpose": "p", "focus": "f", "directives": [], "policies": {}, "run_id": "R",
         "members": [{"agent_id": "kg2-lead-1", "role_title": "Team lead", "role_key": "lead", "parent": None, "model": "opus", "position": 0}]}  # fmt: skip
    spec = parse_spec(d, (tmp_path.parent,))
    spec.team_dir.mkdir()
    charter.write_charter(spec)
    assert (
        "NEVER BLOCK" in (spec.team_dir / "TEAM.md").read_text()
        and "agent-job" in (tmp_path / "CLAUDE.md").read_text()
    )
    assert jobs.NEVER_BLOCK in server.BASE_INSTRUCTIONS
    bin_dir = launcher.install_bin(spec)
    tool = bin_dir / "agent-job"
    assert tool.read_bytes() == JOBS.read_bytes() and os.access(tool, os.X_OK)
    r = subprocess.run([str(tool), "status", "--json"], env={**os.environ, "AGENT_JOBS_DIR": str(tmp_path / "j")}, capture_output=True, text=True, timeout=20)  # fmt: skip
    assert r.returncode == 0 and json.loads(r.stdout)["deploy"]["running"] is None
    sh = launcher.render_launch_sh(spec, spec.members[0], "http://127.0.0.1:8700")
    assert f'export PATH={bin_dir}:"$PATH"' in sh


def _row(kind, content, at=1000.0, **kw):
    stamp = datetime.fromtimestamp(at, UTC).isoformat().replace("+00:00", "Z")
    return json.dumps({"type": kind, "timestamp": stamp, "message": {"content": content}, **kw})


def use(i, name="Bash", **inp):
    return {"type": "tool_use", "id": i, "name": name, "input": inp}


def done(i):
    return {"type": "tool_result", "tool_use_id": i, "content": "x"}


def test_only_an_unanswered_foreground_call_counts_as_blocked(tmp_path):
    now = 1000.0 + 400
    assert blocked.foreground_call([_row("assistant", [use("a", command="make check")])], now) == (
        "Bash",
        400.0,
    )
    for lines_ in (
        [_row("assistant", [use("a")]), _row("user", [done("a")])],
        [_row("assistant", [use("a", run_in_background=True)])],
        [_row("assistant", [use("a", "AskUserQuestion")])],
        [_row("assistant", [use("a")], isSidechain=True)],
        [_row("assistant", [use("a")]), _row("user", "never mind, stop")],  # interrupted
        ["{cut", ""],
    ):
        assert blocked.foreground_call(lines_, now) is None, lines_
    f = tmp_path / "t.jsonl"
    f.write_text(_row("assistant", [use("a", command="secret --token X")]) + "\n")
    assert blocked.blocked_seconds(f, now) == 400
    assert blocked.blocked_seconds(f, 1000.0 + 200) == 0  # under five minutes
    assert blocked.blocked_seconds(tmp_path / "none", now) == 0


def test_a_job_that_calls_agent_job_does_not_wait_for_itself(env):
    inner = (sys.executable, str(JOBS))
    nested = env.start("test", "--", *inner, "test", "--", "/bin/echo", "x")
    out, err = nested.communicate(timeout=15)
    assert nested.returncode == 0 and out == "x\n" and "waiting" not in err
    # through a script, and through a deploy in between
    via = env.start("test", "--", *inner, "deploy", "--", "/bin/sh", "-c", "exit 7")
    assert via.wait(15) == 7
    refused = env.start("deploy", "--", *inner, "test", "--", "/bin/echo", "no")
    out, err = refused.communicate(timeout=15)
    assert refused.returncode == 2 and out == "" and "refused" in err
    assert env.start("test", "--", *inner, "build", "--", "/no/such/command").wait(15) == 127


def test_stopping_the_outer_job_stops_the_nested_one_and_a_left_over_marker_still_queues(env):
    log = env.dir / "log"
    code = f"echo start-in >> {log}; sleep 30; echo end-in >> {log}"
    outer = env.start("test", "--", sys.executable, str(JOBS), "test", "--", "/bin/sh", "-c", code)
    assert wait(lambda: lines(env) == ["start-in"])
    # a process that outlived its job carries the old marker: it waits like anyone else
    stale = subprocess.Popen(
        [sys.executable, str(JOBS), "test", "--", "/bin/sh", "-c", f"echo stale >> {log}"],
        env={**env.env, jobs.HELD: "heavy=1"},
    )
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    outer.send_signal(signal.SIGTERM)
    assert outer.wait(15) == 128 + signal.SIGTERM and stale.wait(15) == 0
    time.sleep(0.3)
    assert lines(env) == ["start-in", "stale"]


@pytest.mark.guard
def test_the_image_copies_every_first_party_package_the_hub_imports():
    root = JOBS.parent.parent
    first_party = {p.parent.name for p in root.glob("*/__init__.py")}
    copied = set(re.findall(r"^COPY (\w+) \./", (root / "Dockerfile").read_text(), re.M))
    seen, todo = set(), ["hub", "brain"]
    while todo:
        pkg = todo.pop()
        seen.add(pkg)
        for src in (root / pkg).rglob("*.py"):
            found = set(re.findall(r"^\s*(?:from|import) (\w+)", src.read_text(), re.M))
            todo += [n for n in found & first_party if n not in seen and n not in todo]
    assert seen <= copied, seen - copied


def test_a_second_test_runs_beside_the_first_only_while_memory_allows_and_order_holds(env):
    env.env["AGENT_JOBS_TEST_SLOTS"] = "2"
    swap(env.free, "20")  # little memory: the first slot only
    a = job(env, "test", "a", secs=3)
    assert wait(lambda: lines(env) == ["start-a"])
    b = job(env, "build", "b", secs=3)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    c = job(env, "test", "c", secs=1)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 2)
    time.sleep(1.0)
    assert lines(env) == ["start-a"]
    swap(env.free, "80")
    assert wait(lambda: "start-b" in lines(env))  # b, not c: first come, first served
    now = env.status()
    assert [e["slot"] for e in now["heavy"]["slots"]] == ["heavy", "heavy-2"] and now["heavy"][
        "of"
    ] == 2
    assert [e["position"] for e in now["heavy"]["queued"]] == [1] and "start-c" not in lines(env)
    assert a.wait(20) == 0 and b.wait(20) == 0 and c.wait(20) == 0
    done = env.status()
    assert done["heavy"]["slots"] == [] and done["memory_free_pct"] == 80
    d = job(env, "test", "d", secs=2)
    env.env["AGENT_JOBS_TEST_SLOTS"] = "1"
    assert wait(lambda: "start-d" in lines(env))
    e = job(env, "test", "e", secs=1)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    assert (
        env.status()["heavy"]["queued"][0]["eta_s"] is not None
    )  # from the jobs that already finished
    assert d.wait(20) == 0 and e.wait(20) == 0


def test_a_job_in_the_second_slot_calling_agent_job_does_not_queue_behind_itself(env):
    env.env["AGENT_JOBS_TEST_SLOTS"] = "2"
    first = job(env, "test", "first", secs=8)
    assert wait(lambda: lines(env) == ["start-first"])
    log = env.dir / "log"
    code = f"{sys.executable} {JOBS} test -- /bin/sh -c 'echo nested >> {log}'"
    second = env.start("test", "--", "/bin/sh", "-c", code)
    assert second.wait(20) == 0 and "nested" in lines(env)
    first.terminate()


# ---- FAST-TESTS: the urgent lane, the worker budget, and trees that already passed ----------------------------------------------
def test_an_urgent_job_goes_to_the_front_of_its_queue_behind_only_other_urgent_ones(env):
    first = job(env, "test", "suite")
    assert wait(lambda: lines(env) == ["start-suite"])
    job(env, "test", "plain-1", secs=0)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    job(env, "build", "plain-2", secs=0)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 2)
    log = env.dir / "log"
    code = f"echo start-urgent >> {log}"
    urgent = env.start("test", "--urgent", "--what", "urgent", "--", "/bin/sh", "-c", code)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 3)
    queued = env.status()["heavy"]["queued"]
    assert [q["what"] for q in queued][:2] == ["urgent", "plain-1"], queued
    assert queued[0]["urgent"] is True and queued[1]["urgent"] is False
    first.terminate()
    assert urgent.wait(20) == 0
    assert wait(lambda: "start-plain-1" in lines(env))
    assert lines(env).index("start-urgent") < lines(env).index(
        "start-plain-1"
    )  # it did not wait its turn
    assert lines(env)[0] == "start-suite"  # and the running job was never stopped for it


def test_two_urgent_jobs_keep_their_own_order_and_the_environment_flag_means_the_same(env):
    first = job(env, "test", "suite")
    assert wait(lambda: lines(env) == ["start-suite"])
    log = env.dir / "log"

    def urgent(name):
        return subprocess.Popen(
            [
                sys.executable,
                str(JOBS),
                "test",
                "--what",
                name,
                "--",
                "/bin/sh",
                "-c",
                f"echo {name} >> {log}",
            ],
            env={**env.env, jobs.URGENT: "1"},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    a = urgent("u-a")
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 1)
    plain = job(env, "test", "plain", secs=0)
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 2)
    b = urgent("u-b")
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 3)
    assert [q["what"] for q in env.status()["heavy"]["queued"]] == ["u-a", "u-b", "plain"]
    first.terminate()
    for p in (a, b, plain):
        assert p.wait(30) == 0
    assert lines(env)[1:] == ["u-a", "u-b", "start-plain", "end-plain"]


def test_a_heavy_job_is_told_its_share_of_the_core_budget_and_a_deploy_is_not(env):
    out = env.dir / "workers"
    env.env["AGENT_JOBS_TEST_SLOTS"] = "2"
    code = f'echo "${{{jobs.WORKERS}:-none}}" >> {out}'
    assert env.start("test", "--", "/bin/sh", "-c", code).wait(15) == 0
    assert env.start("deploy", "--", "/bin/sh", "-c", code).wait(15) == 0
    env.env["AGENT_JOBS_CORE_BUDGET"] = "7"
    assert env.start("build", "--", "/bin/sh", "-c", code).wait(15) == 0
    env.env["AGENT_JOBS_TEST_SLOTS"] = "1"
    assert env.start("build", "--", "/bin/sh", "-c", code).wait(15) == 0
    assert out.read_text().split() == [
        str(max(1, max(1, (os.cpu_count() or 12) - 2) // 2)),  # half of this machine's own budget
        "none",
        "3",
        "7",
    ]  # 10 over 2 slots; none; 7 over 2 (rounded down); 7 over 1
    assert jobs.workers_per_job() >= 1


def git(cwd, *args):
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return done.stdout.strip()


def passes(env, cwd, *args):
    return subprocess.run(
        [sys.executable, str(JOBS), "pass", *args],
        env=env.env,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_a_green_tree_is_recorded_only_from_a_clean_checkout_and_found_by_its_tree_hash(env):
    repo = env.dir / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "one")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    assert passes(env, repo, "check", tree).returncode == 1  # nothing recorded yet
    done = passes(env, repo, "record")
    assert done.returncode == 0 and tree[:12] in done.stdout
    got = passes(env, repo, "check", tree)
    assert got.returncode == 0 and json.loads(got.stdout)["tree"] == tree
    # the same tree under another commit (a merge, a rebase, a re-commit) is the same tested code
    git(repo, "commit", "-q", "--allow-empty", "-m", "same tree, new commit")
    assert (
        git(repo, "rev-parse", "HEAD^{tree}") == tree
        and passes(env, repo, "check", tree).returncode == 0
    )
    # any change to the tree is another tree, and a dirty checkout is never recorded
    (repo / "a.txt").write_text("two\n")
    dirty = passes(env, repo, "record")
    assert dirty.returncode == 3 and "not recorded" in dirty.stdout
    git(repo, "commit", "-q", "-am", "two")
    new = git(repo, "rev-parse", "HEAD^{tree}")
    assert new != tree and passes(env, repo, "check", new).returncode == 1
    (repo / "untracked.txt").write_text("x\n")
    assert (
        passes(env, repo, "record").returncode == 3
    )  # a stray file could change what the tests did
    # junk is refused, not looked up as a path
    for bad in ("../x", "abc", "g" * 40, ""):
        assert passes(env, repo, "check", bad).returncode == 1
    assert passes(env, env.dir, "record").returncode == 2  # not a git checkout
    assert passes(env, repo, "nonsense").returncode == 2


RUNNER_VARS = (
    "VITEST_MAX_WORKERS",
    "VITEST_MAX_THREADS",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
    "CARGO_BUILD_JOBS",
    "GOMAXPROCS",
    "UV_CONCURRENT_BUILDS",
    "MAKEFLAGS",
)


def test_every_common_runner_is_told_the_share_and_an_explicit_choice_is_kept():
    e = jobs.cap_env(5, {"GOMAXPROCS": "2", "PATH": "/bin"})
    assert e["VITEST_MAX_WORKERS"] == e["VITEST_MAX_THREADS"] == "5"
    assert e["PYTEST_XDIST_AUTO_NUM_WORKERS"] == e["CARGO_BUILD_JOBS"] == "5"
    assert e["MAKEFLAGS"] == "-j5" and e["UV_CONCURRENT_BUILDS"] == "5"
    assert e["GOMAXPROCS"] == "2" and e["PATH"] == "/bin"  # kept, not overridden
    assert "NODE_OPTIONS" not in e


@pytest.mark.parametrize(
    ("budget", "slots", "share"), [("10", "1", "10"), ("10", "2", "5"), ("6", "2", "3")]
)
def test_the_runner_variables_carry_the_per_job_share_and_the_job_runs_niced(
    env, budget, slots, share
):
    for v in RUNNER_VARS:
        env.env.pop(v, None)
    env.env["AGENT_JOBS_CORE_BUDGET"], env.env["AGENT_JOBS_TEST_SLOTS"] = budget, slots
    out = env.dir / "out"
    code = f'echo "$VITEST_MAX_WORKERS $PYTEST_XDIST_AUTO_NUM_WORKERS $MAKEFLAGS $(ps -o nice= -p $$)" > {out}'
    assert env.start("test", "--", "/bin/sh", "-c", code).wait(20) == 0
    v, x, mk, nice = out.read_text().split()
    assert (v, x, mk) == (share, share, f"-j{share}") and int(nice) >= 10


def test_a_deploy_is_not_given_a_worker_cap(env):
    for v in RUNNER_VARS:
        env.env.pop(v, None)
    out = env.dir / "out"
    assert (
        env.start(
            "deploy", "--", "/bin/sh", "-c", f'echo "${{VITEST_MAX_WORKERS:-none}}" > {out}'
        ).wait(20)
        == 0
    )
    assert out.read_text().strip() == "none"


def test_a_runner_that_sizes_its_pool_from_the_environment_stays_within_the_share_measured(env):
    """A fake vitest (one busy process per $VITEST_MAX_WORKERS, as vitest sizes its pool) runs through the lane: the CPU `status` measures
    for the job is about the share, not the machine."""
    if (os.cpu_count() or 1) < 4:
        pytest.skip("needs more cores than the share")
    for v in RUNNER_VARS:
        env.env.pop(v, None)
    env.env["AGENT_JOBS_CORE_BUDGET"], env.env["AGENT_JOBS_TEST_SLOTS"] = "2", "1"
    runner = (
        "import os,subprocess,sys,time\n"
        "ps=[subprocess.Popen([sys.executable,'-c','while 1:pass']) for _ in range(int(os.environ['VITEST_MAX_WORKERS']))]\n"
        "time.sleep(30)\n"
    )
    p = env.start("test", "--what", "fake vitest", "--", sys.executable, "-c", runner)
    try:
        assert wait(lambda: len(env.status()["heavy"]["slots"]) == 1)
        time.sleep(5)  # ps %cpu is an average: give the workers time to show
        pct = env.status()["heavy"]["slots"][0]["cpu_pct"]
        assert 50 <= pct <= 2 * 100 + 40, f"{pct}% CPU for a share of 2 workers"
    finally:
        p.terminate()
        p.wait(10)


def test_status_prints_the_live_cpu_of_each_running_job(env):
    p = job(env, "test", "calm", secs=20)
    try:
        assert wait(lambda: "start-calm" in lines(env))
        r = subprocess.run(
            [sys.executable, str(JOBS), "status"], env=env.env, capture_output=True, text=True
        )
        assert re.search(r"running .*calm.*\[\d+% CPU\]", r.stdout), r.stdout
    finally:
        p.terminate()
        p.wait(10)


def test_a_narrowed_pytest_run_is_never_recorded_as_a_green_tree(env):
    repo = env.dir / "repo2"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "one")
    tree = git(repo, "rev-parse", "HEAD^{tree}")
    env.env["PYTEST_ADDOPTS"] = "-k one_test"
    done = passes(env, repo, "record")
    assert done.returncode == 4 and "PYTEST_ADDOPTS" in done.stdout
    assert passes(env, repo, "check", tree).returncode == 1  # nothing remembered
    env.env.pop("PYTEST_ADDOPTS")
    assert passes(env, repo, "record").returncode == 0


def test_a_finished_job_leaves_one_line_of_who_queued_when_and_started_when(env):
    """HUB-WAIT-METRICS: the hub tells time queued for a test from time working by this file (this host only)."""
    before = time.time()
    r = subprocess.run(
        [sys.executable, str(JOBS), "test", "--", sys.executable, "-c", "pass"],
        env={**env.env, "AGENT_TEAM_AGENT": "agent-hub-eng9"},
        capture_output=True, text=True, timeout=60,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    (line,) = (env.dir / "jobs" / "waits.jsonl").read_text().splitlines()
    e = json.loads(line)
    assert (e["who"], e["lane"], e["rc"], e["session"]) == ("agent-hub-eng9", "test", 0, False)
    assert before - 1 <= e["queued"] <= e["started"] <= e["ended"] <= time.time() + 1
    assert set(e) == {
        "who",
        "lane",
        "queued",
        "started",
        "ended",
        "rc",
        "session",
    }  # nothing of the command


# ---- the result it leaves for the hub's ledger (the reader is the session's hook, hub_hook.py `job_rows`) -------------------------------
@pytest.fixture
def ledger(tmp_path, monkeypatch):
    folder = tmp_path / "sessions"
    monkeypatch.setenv("HUB_SESSION_DIR", str(folder))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "s-1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    return folder / "jobs-s-1.jsonl"


def test_a_result_is_never_written_behind_the_readers_back(ledger):
    """The hook renames the file, waits for a writer that holds it, reads it and removes it. All of it while jobs end."""
    from tests.gates.test_fields_and_admissions import hook

    h, got, stop = hook(), [], []

    def read() -> None:
        while not stop or ledger.exists():
            got.extend(r["cmd"] for r in h.job_rows("s-1"))

    ledger.parent.mkdir(mode=0o700)
    reader = threading.Thread(target=read)
    reader.start()
    writers = [
        threading.Thread(
            target=lambda k=k: [jobs._leave_result([f"t{k}-{i}"], 0, 1.7e9) for i in range(40)]
        )
        for k in range(4)
    ]
    for w in writers:
        w.start()
    for w in writers:
        w.join()
    stop.append(1)
    reader.join()
    assert sorted(got) == sorted(f"t{k}-{i}" for k in range(4) for i in range(40))


def test_a_half_written_line_stays_a_line_of_its_own(ledger):
    jobs._leave_result(["one"], 0, 1.0)
    with ledger.open("a") as f:
        f.write('{"cmd": "kil')
    jobs._leave_result(["two"], 0, 1.0)
    lines = ledger.read_text().splitlines()
    assert [json.loads(lines[i])["cmd"] for i in (0, 2)] == ["one", "two"] and len(lines) == 3


def test_a_result_that_cannot_be_left_is_said(ledger, capsys):
    ledger.parent.write_text("a file where the folder should be")
    jobs._leave_result(["make", "check"], 2, 1.0)
    assert "the result (exit 2) could not be left" in capsys.readouterr().err


def test_what_narrows_a_run_and_a_cut_are_part_of_the_recorded_command(ledger, monkeypatch):
    from hub.gates import evidence

    monkeypatch.setenv("PYTEST_ADDOPTS", "-k one")
    jobs._leave_result(["pytest", "-q"], 0, 1.0)
    monkeypatch.delenv("PYTEST_ADDOPTS")
    jobs._leave_result(["pytest", "-q", "x" * 5000], 0, 1.0)
    narrowed, cut = [json.loads(x)["cmd"] for x in ledger.read_text().splitlines()]
    assert narrowed == "PYTEST_ADDOPTS='-k one' pytest -q"
    assert not evidence.ran(narrowed, "pytest -q") and not evidence.ran(cut, "pytest -q")


def test_a_reader_that_hangs_does_not_hold_up_a_finished_job(tmp_path, monkeypatch):
    """The hook reads the file under its lock. One that is stopped, not dead, keeps it: the job is over all the same."""
    monkeypatch.setattr(jobs, "LEAVE_S", 0.2)
    path = tmp_path / "jobs-s.jsonl"
    path.write_text("")
    with path.open("rb") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        jobs._add_line(path, "{}")
    assert path.read_text() == "{}\n"


def test_a_low_disk_holds_a_test_run_but_never_a_deploy(env):
    disk = env.dir / "disk"
    disk.write_text("3.2")
    env.env.update(AGENT_JOBS_DISK_FILE=str(disk), AGENT_JOBS_MIN_FREE_GB="10")
    held = job(env, "test", "suite", secs=0)
    assert wait(lambda: any(q.get("why") == "holding: disk is low" for q in env.status()["heavy"]["queued"]))  # fmt: skip
    s = env.status()
    assert s["disk_free_gb"] == 3.2 and s["disk_hold"] == "holding: disk is low (3.2 GB free, floor 10 GB)"  # fmt: skip
    assert s["heavy"]["queued"][0]["eta_s"] is None and lines(env) == []
    text = env.start("status").communicate(timeout=20)[0]
    assert "disk: holding: disk is low (3.2 GB free, floor 10 GB)" in text
    assert job(env, "deploy", "deploy", secs=0).wait(15) == 0
    assert lines(env) == ["start-deploy", "end-deploy"]
    swap(disk, "40")
    assert held.wait(15) == 0
    assert lines(env)[2:] == ["start-suite", "end-suite"]
    assert env.status()["disk_hold"] == ""


def test_a_disk_that_cannot_be_read_holds_nothing(env):
    env.env.update(AGENT_JOBS_DISK_FILE=str(env.dir / "no-such-file"), AGENT_JOBS_MIN_FREE_GB="10")
    assert job(env, "test", "suite", secs=0).wait(15) == 0
    s = env.status()
    assert s["disk_free_gb"] is None and s["disk_hold"] == ""


def test_without_a_setting_heavy_work_waits_under_15_gb(env):
    disk = env.dir / "disk"
    env.env.pop("AGENT_JOBS_MIN_FREE_GB", None)
    env.env["AGENT_JOBS_DISK_FILE"] = str(disk)
    disk.write_text("14.9")
    held = [job(env, lane, lane, secs=0) for lane in ("test", "drill")]
    assert wait(lambda: all(env.status()[q]["queued"] for q in ("heavy", "drill")))
    assert env.status()["disk_hold"] == "holding: disk is low (14.9 GB free, floor 15 GB)"
    assert job(env, "deploy", "ship", secs=0).wait(15) == 0  # a deploy is never held
    assert lines(env) == ["start-ship", "end-ship"]
    swap(disk, "15.0")
    assert [p.wait(15) for p in held] == [0, 0]


# ---- the drill lane and the message about an idle job


def test_a_drill_has_one_slot_of_its_own_beside_a_test(env):
    job(env, "test", "t1")
    assert wait(lambda: env.status()["heavy"]["slots"])
    first = job(env, "drill", "d2")
    assert wait(lambda: env.status()["drill"]["slots"])
    second = job(env, "drill", "d3", secs=0)
    assert wait(lambda: [q["what"] for q in env.status()["drill"]["queued"]] == ["d3"])
    assert "start-d3" not in lines(env) and len(env.status()["heavy"]["slots"]) == 1
    first.terminate()
    assert second.wait(15) == 0


def test_a_drill_takes_the_place_of_the_second_test_and_tests_without_end_cannot_keep_it_out(env):
    env.env["AGENT_JOBS_TEST_SLOTS"] = "2"
    running = [job(env, "test", "t1"), job(env, "test", "t2")]
    assert wait(lambda: len(env.status()["heavy"]["slots"]) == 2)
    drill = job(env, "drill", "d")
    assert wait(lambda: any("leave no room" in str(q.get("why")) for q in env.status()["drill"]["queued"]))  # fmt: skip
    more = [job(env, "test", f"more{i}") for i in range(3)]  # always another test behind
    assert wait(lambda: len(env.status()["heavy"]["queued"]) == 3)
    assert "start-d" not in lines(env)
    running[0].terminate()
    assert wait(lambda: "start-d" in lines(env))  # the drill, not the next test
    time.sleep(1.5)
    assert not [x for x in lines(env) if x.startswith("start-more")]
    running[1].terminate()  # one test may always run beside it
    assert wait(lambda: len([x for x in lines(env) if x.startswith("start-more")]) == 1)
    time.sleep(1.5)
    assert len(env.status()["heavy"]["slots"]) == 1 and env.status()["drill"]["slots"]
    drill.terminate()  # its place goes back to the tests
    assert wait(lambda: len([x for x in lines(env) if x.startswith("start-more")]) == 2)
    for p in more:
        p.terminate()


def test_a_drill_that_gives_up_gives_its_place_back(env):
    env.env["AGENT_JOBS_TEST_SLOTS"] = "2"
    running = [job(env, "test", "t1"), job(env, "test", "t2")]
    assert wait(lambda: len(env.status()["heavy"]["slots"]) == 2)
    drill = job(env, "drill", "d")
    assert wait(lambda: any("leave no room" in str(q.get("why")) for q in env.status()["drill"]["queued"]))  # fmt: skip
    drill.kill()
    drill.wait(10)
    running[0].terminate()
    assert job(env, "test", "after", secs=0).wait(15) == 0


def test_a_drill_waits_for_memory_like_a_test(env):
    env.pressure.write_text("2")
    p = job(env, "drill", "held", secs=0)
    assert wait(lambda: any("memory" in str(q.get("why")) for q in env.status()["drill"]["queued"]))
    assert not lines(env)
    swap(env.pressure, "1")
    assert p.wait(15) == 0 and lines(env) == ["start-held", "end-held"]


def test_a_drill_is_not_started_from_inside_a_test_job_but_a_test_may_run_inside_a_drill(env):
    p = env.start("test", "--", sys.executable, str(JOBS), "drill", "--", "/usr/bin/true")
    _, err = p.communicate(timeout=30)
    assert p.returncode == 2 and "a drill is not started from inside" in err
    assert env.start("drill", "--", sys.executable, str(JOBS), "test", "--", "/usr/bin/true").wait(30) == 0  # fmt: skip


class StandInHub(ThreadingHTTPServer):
    """Notes what is posted to it; `answer` is the status it gives."""

    answer = 201

    def __init__(self) -> None:
        hub, got = self, []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["body"]
                got.append((self.path, self.headers["Authorization"], body))
                self.send_response(hub.answer)
                self.end_headers()

            def log_message(self, *_):
                pass

        super().__init__(("127.0.0.1", 0), Handler)
        self.got: list[tuple[str, str, str]] = got
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture
def asked():
    server = StandInHub()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def idle_job(folder: Path, **more) -> int:
    """`owner`'s test job, marked idle, holding the first slot; returns the lock to close."""
    folder.mkdir(exist_ok=True)
    note = {"who": "owner", "lane": "test", "what": "pytest -n 4", "pid": 123, "since": 100.0, "idle_since": 100.0}  # fmt: skip
    (folder / "heavy.holder").write_text(json.dumps({**note, **more}))
    fd = os.open(folder / "heavy.lock", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def test_a_job_that_waits_asks_the_owner_of_an_idle_one_once_when_switched_on(env, asked):
    env.env.update(HUB_URL=asked.url, HUB_TOKEN="waiter-token")
    fd = idle_job(env.dir / "jobs")
    try:
        off = job(env, "test", "w1", who="waiter", secs=0)
        assert wait(lambda: env.status()["heavy"]["queued"])
        assert not wait(lambda: asked.got, timeout=1.5)  # off until switched on
        off.terminate()
        off.wait(10)
        assert env.start("ask", "on").wait(15) == 0
        job(env, "test", "w2", who="waiter", secs=0)
        assert wait(lambda: asked.got)
        job(env, "test", "w3", who="other", secs=0)
        assert wait(lambda: len(env.status()["heavy"]["queued"]) == 2)
        assert not wait(lambda: len(asked.got) > 1, timeout=1.5)
        ((path, auth, body),) = asked.got
        assert (path, auth) == ("/v1/dm/owner/messages", "Bearer waiter-token")
        assert "done nothing" in body and "pytest -n 4" in body and "Nothing is stopped" in body
    finally:
        os.close(fd)


@pytest.fixture
def waiter(tmp_path, monkeypatch, asked):
    """This process as a job that waits, the switch on and a clock of its own."""
    folder = tmp_path / "jobs"
    for name, value in {"AGENT_JOBS_DIR": str(folder), "AGENT_TEAM_AGENT": "waiter", "HUB_URL": asked.url,
                        "HUB_TOKEN": "waiter-token"}.items():  # fmt: skip
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HUB_TOKEN_FILE", raising=False)
    now = [1000.0]
    monkeypatch.setattr(jobs, "clock", lambda: now[0])
    assert jobs.main(["ask", "on"]) == 0
    return now


def ask() -> None:
    jobs.ask_idle(jobs.HEAVY)


def test_it_asks_again_after_an_hour_or_for_another_job(waiter, tmp_path, asked):
    fd = idle_job(tmp_path / "jobs")
    try:
        ask()
        waiter[0] += jobs.ASK_AGAIN_S - 1
        ask()
        assert len(asked.got) == 1
        waiter[0] += 2
        ask()
        assert len(asked.got) == 2
    finally:
        os.close(fd)
    fd = idle_job(tmp_path / "jobs", pid=456)
    try:
        ask()
        assert len(asked.got) == 3
    finally:
        os.close(fd)
    ask()  # the slot is free: the note a killed job left counts for nothing
    assert len(asked.got) == 3


@pytest.mark.parametrize(
    "why", ["own job", "it works", "switched off", "no token", "no name", "away"]
)
def test_no_message(waiter, tmp_path, monkeypatch, asked, why):
    fd = idle_job(tmp_path / "jobs")
    if why == "it works":
        (tmp_path / "jobs" / "heavy.holder").write_text('{"who": "owner", "pid": 123, "since": 1}')
    elif why == "own job":
        monkeypatch.setenv("AGENT_TEAM_AGENT", "owner")
    elif why == "switched off":
        assert jobs.main(["ask", "off"]) == 0
    elif why == "no token":
        monkeypatch.delenv("HUB_TOKEN")
    elif why == "no name":
        monkeypatch.delenv("AGENT_TEAM_AGENT")
    else:
        monkeypatch.setenv("HUB_URL", "http://hub.example")  # a token never travels in the clear
    try:
        ask()
        assert asked.got == []
    finally:
        os.close(fd)


def test_a_refusal_is_not_repeated_and_a_hub_that_is_away_is_asked_again(waiter, tmp_path, monkeypatch, asked):  # fmt: skip
    fd = idle_job(tmp_path / "jobs")
    try:
        monkeypatch.setenv("HUB_URL", "http://127.0.0.1:1")
        ask()
        monkeypatch.setenv("HUB_URL", asked.url)
        asked.answer = 404
        ask()
        ask()
        assert len(asked.got) == 1
    finally:
        os.close(fd)
