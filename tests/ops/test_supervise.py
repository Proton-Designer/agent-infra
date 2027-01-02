"""BRAIN-MCP-ORPHANS: a deploy stopped brain-mcp's launchd job but left its inner uv and uvicorn running with parent 1."""

from __future__ import annotations

import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ops import health as hl
from ops import offnote, supervise
from ops.config import argv

REPO = Path(__file__).resolve().parents[2]
SUP = REPO / "ops" / "supervise.py"
# a shell that starts a grandchild and records its pid, like `uv run` around the real service
CHAIN = 'sleep 60 & echo $! > "$1"; wait'


def wait_for(cond, secs: float = 10.0) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def alive(pid: int) -> bool:
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return r.returncode == 0 and not r.stdout.strip().startswith("Z")


def start(tmp_path: Path, script: str, grace: float = 10.0) -> tuple[subprocess.Popen, int]:
    mark = tmp_path / "pid"
    code = (
        f"import sys; sys.path.insert(0, {str(SUP.parent)!r}); import supervise; "
        f"sys.exit(supervise.run(sys.argv[1:], grace={grace}))"
    )
    p = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", code, "/bin/sh", "-c", script, "x", str(mark)]
    )
    assert wait_for(lambda: mark.exists() and mark.read_text().strip() != "")
    return p, int(mark.read_text())


def test_a_stop_takes_the_whole_chain_with_it(tmp_path):
    p, grandchild = start(tmp_path, CHAIN)
    assert os.getpgid(grandchild) != os.getpgid(p.pid)  # the service has its own process group
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 0
    assert wait_for(lambda: not alive(grandchild))


def test_a_service_that_ignores_sigterm_is_killed_after_the_grace(tmp_path):
    p, grandchild = start(tmp_path, f"trap '' TERM; {CHAIN}", grace=0.5)
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 128 + signal.SIGKILL
    assert wait_for(lambda: not alive(grandchild))


def test_what_a_finished_command_leaves_running_goes_too_and_its_code_is_kept(tmp_path):
    p, grandchild = start(tmp_path, 'sleep 60 & echo $! > "$1"; exit 3')
    assert p.wait(timeout=10) == 3
    assert wait_for(lambda: not alive(grandchild))


def test_killing_the_process_launchd_holds_still_ends_the_service(tmp_path):
    mark = tmp_path / "pid"
    p = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-S",
            str(SUP),
            "--guard",
            "--",
            "/bin/sh",
            "-c",
            CHAIN,
            "x",
            str(mark),
        ]
    )
    assert wait_for(lambda: mark.exists() and mark.read_text().strip() != "")
    grandchild = int(mark.read_text())
    p.kill()  # no `uv` above it any more: the guard's child must notice by itself
    p.wait(timeout=10)
    assert wait_for(lambda: not alive(grandchild))


def test_a_stop_and_an_exit_code_pass_through_the_guard(tmp_path):
    base = [sys.executable, "-I", "-S", str(SUP), "--guard", "--", "/bin/sh", "-c"]
    assert subprocess.run([*base, "exit 3"], timeout=20).returncode == 3
    mark = tmp_path / "pid"
    p = subprocess.Popen([*base, CHAIN, "x", str(mark)])
    assert wait_for(lambda: mark.exists() and mark.read_text().strip() != "")
    p.send_signal(signal.SIGTERM)
    assert p.wait(timeout=10) == 0
    assert wait_for(lambda: not alive(int(mark.read_text())))


def test_a_guard_that_is_gone_before_its_child_looks_still_ends_the_service(tmp_path):
    """The guard dies between the fork and the child's first look at its parent: held here until it has."""
    early = tmp_path / "early.py"
    early.write_text(
        f"import os, sys, time\nsys.path.insert(0, {str(SUP.parent)!r})\nimport supervise\nreal = os.fork\n"
        "def fork():\n    if real():\n        os._exit(0)\n    while os.getppid() != 1:\n        time.sleep(0.01)\n"
        "    return 0\n"
        "os.fork = fork\nsys.exit(supervise.main(['--guard', '--', '/bin/sleep', '30']))\n"
    )
    # the service holds the pipe: `run` returns only when nothing of it is left
    subprocess.run([sys.executable, str(early)], capture_output=True, timeout=15)


@pytest.mark.guard
def test_ops_run_goes_through_the_supervisor():
    assert SUP.is_file() and supervise.GRACE_S < 5  # before launchd's own exit timeout
    src = (REPO / "ops" / "__main__.py").read_text()
    run = src[src.index("def cmd_run") : src.index("def _indexer_running")]
    flat = " ".join(run.split())  # however the formatter breaks the line
    assert '"-I", "-S", str(REPO / "ops" / "supervise.py"), "--guard",' in flat


def test_brain_mcp_stops_although_a_client_holds_its_stream_open(tmp_path):
    """The root cause: uvicorn waits for open connections for ever unless told otherwise. Runs the production flags."""
    (tmp_path / "held.py").write_text(
        "import asyncio\n"
        "async def app(scope, receive, send):\n"
        "    if scope['type'] != 'http': return\n"
        "    await send({'type': 'http.response.start', 'status': 200, 'headers': []})\n"
        "    while True:\n"
        "        await send({'type': 'http.response.body', 'body': b'.', 'more_body': True})\n"
        "        await asyncio.sleep(0.2)\n"
    )
    flags = argv("brain-mcp", sys.executable)
    flags = flags[flags.index("--host") :]
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    flags[flags.index("--port") + 1] = str(port)
    p = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "held:app", "--app-dir", str(tmp_path), *flags],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:

        def listening() -> bool:
            with socket.socket() as sk:
                return sk.connect_ex(("127.0.0.1", port)) == 0

        assert wait_for(listening, 20)
        with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
            c.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
            assert c.recv(100)
            p.send_signal(signal.SIGTERM)
            p.wait(timeout=10)
    finally:
        if p.poll() is None:
            p.kill()


# ----------------------------------------------------------------------------- status: memory and leftovers
PS = """\
    1     0   9000 /sbin/launchd
  100     1  10240 /opt/homebrew/bin/uv run --frozen --no-dev python -m ops run brain-mcp
  101   100   9216 /x/python -I -S /d/ops/supervise.py /opt/homebrew/bin/uv run uvicorn --factory brain.mcp.__main__:build
  102   101  10240 /opt/homebrew/bin/uv run --project /d uvicorn --factory brain.mcp.__main__:build --port 8710
  103   102  30720 /Users/a/Library/Application Support/x/python /x/uvicorn --factory brain.mcp.__main__:build --port 8710
  200     1  10240 /opt/homebrew/bin/uv run --project /d uvicorn --factory brain.mcp.__main__:build --port 8710
  201   200  20480 /x/python /x/uvicorn --factory brain.mcp.__main__:build --port 8710
  300     1  40960 /x/python -m brain run
  500     1   9216 /d/.venv/bin/python -I -S /d/ops/supervise.py --name hub -- /d/.venv/bin/python -m hub.serve --port 8700
  501   500  30720 /d/.venv/bin/python -m hub.serve --port 8700
  400   399  60000 /x/python -m brain.jarvis_memory read abc
  401   399  60000 /x/python -m brain.write_mcp
"""


def test_memory_counts_each_service_once_and_lists_leftovers_apart():
    procs = hl.parse_ps(PS)
    assert [p.pid for p in hl.orphans(procs)] == [200, 201, 300]
    used = hl.rss_mb(procs)["hub+brain"]
    assert (
        used == 9 + 30 + 9 + 30
    )  # no uv layers, no leftovers, no one-off CLIs or the librarian's write server; a supervisor under launchd is no leftover


def test_ops_ram_warns_about_leftovers(monkeypatch, capsys):
    from ops.__main__ import main

    monkeypatch.setattr(hl, "processes", lambda: hl.parse_ps(PS))
    assert main(["ram"]) == 0
    out = capsys.readouterr().out
    assert "ok   hub+brain" in out and "WARN orphans" in out and "pids 200 201 300" in out


# ------------------------------------------------------------------------- ONE-HUB 1b: a start after a wrapper killed alone


def named(
    tmp_path: Path, takeover: str, mark: str, script: str = CHAIN, grace: float = 0.5
) -> tuple[subprocess.Popen, int]:
    """supervise.py as launchd gets it; returns it and the pid of the grandchild."""
    out = tmp_path / mark
    argv = ["--name", "hub", "--run-dir", str(tmp_path / "run"), "--takeover", takeover, "--"]
    p = subprocess.Popen(
        [sys.executable, "-I", "-S", str(SUP), *argv, "/bin/sh", "-c", script, "x", str(out)]
    )
    assert wait_for(lambda: out.exists() and out.read_text().strip() != "")
    grandchild = int(out.read_text())
    # the wrapper writes the record just AFTER it starts the service: on a busy machine the service speaks first
    assert wait_for(lambda: os.getpgid(grandchild) in recorded(tmp_path))
    return p, grandchild


def recorded(tmp_path: Path) -> list[int]:
    try:
        return [
            g["pgid"] for g in json.loads((tmp_path / "run" / "hub.json").read_text())["groups"]
        ]
    except OSError:  # not written yet; it is swapped in whole, so never half
        return []


def orphan(tmp_path: Path, script: str = CHAIN, mark: str = "first") -> int:
    p, grandchild = named(tmp_path, "on", mark, script)
    p.kill()  # the wrapper alone: nothing tells the service
    p.wait()
    assert alive(grandchild)
    return grandchild


def incidents(tmp_path: Path) -> list[dict]:
    path = tmp_path / "run" / "incidents.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def end(*processes: subprocess.Popen, pids: tuple[int, ...] = ()) -> None:
    for p in processes:
        p.terminate()
        p.wait(timeout=20)
    for pid in pids:
        if alive(pid):
            os.killpg(os.getpgid(pid), signal.SIGKILL)


def test_a_new_start_ends_the_service_a_killed_wrapper_left(tmp_path):
    old = orphan(tmp_path)
    p, new = named(tmp_path, "on", "second")
    try:
        assert not alive(old) and alive(new)
        assert [(x["key"], x["did"], x["held"]) for x in incidents(tmp_path)] == [
            ("hub:left-over", "ended it before the start", True)
        ]
        assert (tmp_path / "run" / "hub.json").stat().st_mode & 0o777 == 0o600
    finally:
        end(p, pids=(old,))


def test_practice_only_says_it_would_and_does_not_forget_the_old_one_at_the_next_start(tmp_path):
    old = orphan(tmp_path)
    p, _ = named(tmp_path, "practice", "second")
    end(p)
    p, _ = named(
        tmp_path, "practice", "third"
    )  # a second failed start must still know of the first service
    try:
        assert alive(old)
        assert [(x["did"], x["held"]) for x in incidents(tmp_path)] == [
            ("would end it before the start", None)
        ]  # one line a group
        record = json.loads((tmp_path / "run" / "hub.json").read_text())
        assert old in [
            pid for g in record["groups"] for pid in supervise.members(g, supervise.processes())
        ]
        p2 = subprocess.run([sys.executable, "-I", "-S", str(SUP), "--members", str(tmp_path / "run" / "hub.json")], capture_output=True, text=True, timeout=30)  # fmt: skip
        assert str(old) in p2.stdout.split()
    finally:
        end(p, pids=(old,))


def test_off_leaves_it_and_writes_no_line(tmp_path):
    old = orphan(tmp_path)
    p, _ = named(tmp_path, "off", "second")
    try:
        assert alive(old) and incidents(tmp_path) == []
    finally:
        end(p, pids=(old,))


def test_a_left_service_that_ignores_sigterm_is_killed(tmp_path):
    old = orphan(tmp_path, f"trap '' TERM; {CHAIN}")
    p, new = named(tmp_path, "on", "second")
    try:
        assert not alive(old) and alive(new)
    finally:
        end(p, pids=(old,))


def test_a_strangers_process_with_a_recorded_number_and_a_record_of_another_boot_are_not_touched(
    tmp_path,
):
    stranger = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        table = supervise.processes()
        start = table[stranger.pid][1]
        ours = {"pgid": stranger.pid, "start": start}
        assert supervise.members(ours, table) == [stranger.pid]
        assert (
            supervise.members({"pgid": stranger.pid, "start": start - 100}, table) == []
        )  # the number was given out again
        assert (
            supervise.members({"pgid": stranger.pid, "start": start + 100}, table) == []
        )  # and older than the record
        assert supervise.left_over({"boot": "another", "groups": [ours]}) == []
        assert supervise.left_over({"boot": supervise.boot_session(), "groups": [ours]}) == [ours]
        assert (
            supervise.members({"pgid": os.getpgrp(), "start": 0}, table) == []
        )  # never its own group
    finally:
        stranger.kill()
        stranger.wait()


def test_a_first_start_without_a_record_just_starts(tmp_path):
    p, grandchild = named(tmp_path, "on", "first")
    try:
        assert alive(grandchild) and incidents(tmp_path) == []
        assert (
            json.loads((tmp_path / "run" / "hub.json").read_text())["boot"]
            == supervise.boot_session()
        )
    finally:
        end(p, pids=(grandchild,))


def groups(tmp_path: Path) -> list[int]:
    return [g["pgid"] for g in json.loads((tmp_path / "run" / "hub.json").read_text())["groups"]]


def test_a_clean_stop_leaves_no_entry_and_a_killed_wrapper_leaves_one(tmp_path):
    p, grandchild = named(tmp_path, "on", "first")
    group = os.getpgid(grandchild)
    assert wait_for(lambda: groups(tmp_path) == [group])
    end(p)
    assert groups(tmp_path) == [] and not alive(grandchild)
    old = orphan(tmp_path, mark="again")  # "first" still holds the stopped one's pid
    try:
        assert groups(tmp_path) == [os.getpgid(old)]
    finally:
        end(pids=(old,))


def test_a_service_that_ends_by_itself_leaves_no_entry(tmp_path):
    argv = [
        "--name",
        "hub",
        "--run-dir",
        str(tmp_path / "run"),
        "--takeover",
        "on",
        "--",
        "/bin/sh",
        "-c",
        "sleep 1; exit 3",
    ]
    assert subprocess.run([sys.executable, "-I", "-S", str(SUP), *argv], timeout=30).returncode == 3
    assert groups(tmp_path) == []


def test_the_start_time_does_not_depend_on_the_callers_time_zone(tmp_path, monkeypatch):
    own = supervise.processes()[os.getpid()][1]
    monkeypatch.setenv("TZ", "Pacific/Kiritimati")
    time.tzset()
    try:
        assert supervise.processes()[os.getpid()][1] == own
    finally:
        monkeypatch.undo()
        time.tzset()


def test_a_ps_that_fails_forgets_nothing_and_ends_nothing(tmp_path, monkeypatch):
    stranger = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        record = str(tmp_path / "run" / "hub.json")
        left = {"pgid": stranger.pid, "start": supervise.processes()[stranger.pid][1]}
        supervise.write_record(record, [left, {"pgid": 999999, "start": 1.0}])
        monkeypatch.setattr(supervise, "processes", dict)  # `ps` timed out: an empty table
        supervise.forget(record, 999999)  # only the group we watched ending goes
        assert supervise.read_record(record)["groups"] == [left]
        assert supervise.clear_the_way("hub", str(tmp_path / "run"), "on", 0.1, []) == [left]
        assert alive(stranger.pid) and incidents(tmp_path) == []
    finally:
        stranger.kill()
        stranger.wait()


def test_a_start_noted_by_the_clock_still_finds_the_service(tmp_path):
    p = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    try:
        table = supervise.processes()
        noted = {"pgid": p.pid, "start": int(time.time()), "about": True}
        assert supervise.members(noted, table) == [p.pid]
        assert (
            supervise.members({**noted, "start": noted["start"] + 60}, table) == []
        )  # a stranger's number
    finally:
        p.kill()
        p.wait()


# ------------------------------------------------------------------------------------- phase 5: the starts of a service


@pytest.fixture
def data(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path))
    monkeypatch.delenv("AGENT_INFRA_OFF_DIR", raising=False)
    (tmp_path / "run").mkdir()
    return tmp_path


def test_three_starts_nobody_asked_for_in_half_an_hour_are_flapping(data):
    run, note = str(data / "run"), "com.agent-infra.hub"
    supervise.note_start(run, "hub")
    offnote.write(note, "reload", time.time() + 600, os.getpid())  # as a reload does around itself
    supervise.note_start(run, "hub")
    offnote.write(note, "the reload failed", time.time() - 1, os.getpid())
    supervise.note_start(run, "hub")
    assert [r["planned"] for r in supervise.starts(run, "hub")] == [False, True, False]
    assert supervise.flapping(run, "hub") == 0
    supervise.note_start(run, "hub")
    assert supervise.flapping(run, "hub") == 3
    assert supervise.flapping(run, "hub", time.time() + supervise.FLAP_S + 1) == 0
    assert supervise.flapping(run, "brain-mcp") == 0


def test_a_start_while_a_deploy_or_a_restart_is_at_work_was_asked_for(data):
    run = str(data / "run")
    assert supervise.planned_start(run, "hub") is False
    with open(data / "run" / "deploy.lock", "w") as held:  # as ops/hold.py holds it
        fcntl.flock(held, fcntl.LOCK_EX)
        assert supervise.planned_start(run, "hub") is True
    assert supervise.planned_start(run, "hub") is False
    (data / "restart.lock").write_text("1")  # `prod.sh restart`
    assert supervise.planned_start(run, "hub") is True
    os.utime(data / "restart.lock", (1, 1))
    assert supervise.planned_start(run, "hub") is False


def test_only_the_last_starts_are_kept_and_a_broken_list_stops_no_start(data, monkeypatch):
    run = str(data / "run")
    monkeypatch.setattr(supervise, "planned_start", lambda *a: False)
    (data / "run" / "hub.starts").write_text("{not a list")
    for _ in range(supervise.STARTS_KEPT + 5):
        supervise.note_start(run, "hub")
    assert len(supervise.starts(run, "hub")) == supervise.STARTS_KEPT
    supervise.note_start("/dev/null/run", "hub")  # nowhere to write: no error


def test_the_wrapper_writes_each_start_down(data):
    p, _ = named(data, "off", "first")
    try:
        assert wait_for(lambda: [r["planned"] for r in supervise.starts(str(data / "run"), "hub")] == [False])  # fmt: skip
    finally:
        end(p)


def test_the_start_after_a_repair_of_the_keeper_is_marked_and_only_that_one(data, monkeypatch):
    run = str(data / "run")
    monkeypatch.setattr(supervise, "planned_start", lambda *a: False)
    for _ in range(3):
        supervise.mark_repair(run, "hub")
        supervise.note_start(run, "hub")
    assert [r.get("by") for r in supervise.starts(run, "hub")] == ["keeper"] * 3
    # they count for the off-site alarm, not for "starts nobody asked for"
    assert (
        supervise.flapping(run, "hub") == 3 and supervise.flapping(run, "hub", keepers=False) == 0
    )
    supervise.note_start(run, "hub")  # the mark was used up
    supervise.mark_repair(run, "hub")
    os.utime(data / "run" / "hub.repair", (1, 1))  # a step that did not work, long ago
    supervise.note_start(run, "hub")
    assert [r.get("by") for r in supervise.starts(run, "hub")][-2:] == [None, None]
