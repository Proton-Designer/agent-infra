"""The keeper's steps (ops/keeper_hands.py) on real processes that this test starts, and a made-up launchctl."""

from __future__ import annotations

import ast
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ops import keeper_hands as kh
from ops import supervise
from tests.scripts import fake_launchctl

# a top process with a child, both deaf to SIGTERM; it prints the child's number
DEAF = (
    "import signal,subprocess,sys,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
    "c=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)'],"
    "start_new_session=%s);print(c.pid,flush=True);time.sleep(60)"
)


def start(apart=False):
    p = subprocess.Popen([sys.executable, "-c", DEAF % apart], stdout=subprocess.PIPE, text=True)
    assert p.stdout is not None
    return p, int(p.stdout.readline())


def gone(pid, limit=5.0):
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if pid not in supervise.processes():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def stranger():
    p = subprocess.Popen(["/bin/sleep", "60"])
    yield p
    assert p.poll() is None, "somebody else's process was ended"
    p.kill()
    p.wait()


def test_kill_ends_the_whole_tree_even_when_it_is_frozen_and_nobody_else(tmp_path, stranger):
    top, child = start(apart=True)
    os.kill(top.pid, signal.SIGSTOP)
    assert kh.kill(top.pid, str(tmp_path / "none.json")) == ""
    assert top.wait(5) == -signal.SIGKILL and gone(child)


def test_kill_also_ends_the_group_the_wrapper_wrote_down(tmp_path, stranger):
    left, child = start()  # a process group of an earlier start, not below the top process
    top, other = start()
    apart = subprocess.Popen(["/bin/sleep", "60"], start_new_session=True)
    table = supervise.processes()
    record = tmp_path / "hub.json"
    supervise.write_record(str(record), [{"pgid": apart.pid, "start": table[apart.pid][1]}])
    assert kh.kill(top.pid, str(record)) == ""
    assert apart.wait(5) == -signal.SIGKILL and top.wait(5) == -signal.SIGKILL and gone(other)
    assert left.poll() is None  # written down nowhere: not touched
    for p in (left.pid, child):
        os.kill(p, signal.SIGKILL)
    left.wait()


def test_a_number_that_went_to_somebody_else_meanwhile_gets_no_signal(
    tmp_path, monkeypatch, stranger
):
    real = supervise.processes()
    later = {p: (g, at + 5) for p, (g, at) in real.items()}
    looks = iter([real, later])
    monkeypatch.setattr(kh.supervise, "processes", lambda: next(looks))
    assert kh.kill(stranger.pid, str(tmp_path / "none.json")) == "nothing was left to end"


@pytest.mark.parametrize("pid", [0, 1, -1])
def test_an_unknown_process_is_never_killed(pid, tmp_path, monkeypatch):
    monkeypatch.setattr(os, "kill", lambda *a: pytest.fail("a signal"))
    assert kh.kill(pid, str(tmp_path / "none.json")) != ""


def test_it_never_ends_itself_or_whoever_started_it(tmp_path):
    assert os.getpid() not in kh.targets(os.getppid(), str(tmp_path / "none.json"))
    assert os.getppid() not in kh.targets(os.getppid(), str(tmp_path / "none.json"))


def test_no_process_list_no_signal(tmp_path, monkeypatch, stranger):
    monkeypatch.setattr(kh.supervise, "processes", dict)
    assert "could not be listed" in kh.kill(stranger.pid, str(tmp_path / "none.json"))


def test_term_and_load(tmp_path, monkeypatch):
    bin_, state, log = tmp_path / "launchctl", tmp_path / "state", tmp_path / "log"
    fake_launchctl.install(bin_, state, log)
    monkeypatch.setenv("LAUNCHCTL", str(bin_))
    me = f"gui/{os.getuid()}"
    plist = tmp_path / "com.agent-infra.hub.plist"
    assert kh.load("com.agent-infra.hub", str(plist)) == ""
    assert kh.load("com.agent-infra.hub", str(plist)) == "it is loaded already"
    assert kh.term("com.agent-infra.hub") == ""
    assert [line.split(" ", 1)[1] for line in log.read_text().splitlines()] == [
        f"print {me}/com.agent-infra.hub", f"bootstrap {me} {plist}", f"print {me}/com.agent-infra.hub",
        f"kill SIGTERM {me}/com.agent-infra.hub",
    ]  # fmt: skip
    (state / "loaded" / "com.agent-infra.hub").unlink()
    (state / "always_fail").write_text("")
    assert "could not load it" in kh.load("com.agent-infra.hub", str(plist))


@pytest.mark.guard
def test_it_is_written_for_the_oldest_python_it_may_meet():
    ast.parse(Path(kh.__file__).read_text(), feature_version=(3, 9))
    assert json.dumps(kh.parents()) != "{}"
