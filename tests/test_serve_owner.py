"""ONE-HUB 1a: one hub per database. A second `hub.serve` ends before any of the start-up has run."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from hub.db import owner

REPO = Path(__file__).resolve().parents[1]
# the real hub.serve with the two waits short
SERVE = "import sys; from hub import serve; from hub.db import owner; serve.HOLD_S = 0; owner.WAIT_S = 0.5; raise SystemExit(serve.main(sys.argv[1:]))"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def env(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "PYTHONPATH": str(REPO),
        "HUB_DB_PATH": str(tmp_path / "hub.db"),
    }


def hub(tmp_path: Path, port: int) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-c", SERVE, "--port", str(port)], cwd=tmp_path, env=env(tmp_path), text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )  # fmt: skip


def answers(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=2) as got:  # noqa: S310
            return got.status == 200
    except OSError:
        return False


def wait_for(cond, secs: float = 30.0) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


def test_a_second_hub_on_the_same_database_runs_none_of_the_start_up(tmp_path):
    held = owner.take(str(tmp_path / "hub.db"))
    try:
        second = hub(tmp_path, free_port())
        out, _ = second.communicate(timeout=60)
    finally:
        os.close(held)
    assert second.returncode == 75, out
    assert f"another hub (pid {os.getpid()}) works on this database" in out
    assert not (
        tmp_path / "hub.db"
    ).exists()  # no migration, no seed, no presence reset: the database was not even opened


def test_a_taken_port_is_the_same_exit_and_also_before_the_start_up(tmp_path):
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        second = hub(tmp_path, busy.getsockname()[1])
        out, _ = second.communicate(timeout=60)
    assert second.returncode == 75, out
    assert "cannot be bound" in out and not (tmp_path / "hub.db").exists()


def test_a_hub_starts_serves_holds_the_database_and_stops_cleanly(tmp_path):
    port = free_port()
    p = hub(tmp_path, port)
    try:
        assert wait_for(lambda: answers(port))
        with pytest.raises(owner.Taken) as taken:
            owner.take(str(tmp_path / "hub.db"), wait_s=0)
        assert taken.value.pid == p.pid
        p.send_signal(signal.SIGTERM)
        assert p.wait(timeout=20) == 0
        os.close(owner.take(str(tmp_path / "hub.db"), wait_s=0))
    finally:
        if p.poll() is None:
            p.kill()
            p.wait()


HOLD = "import sys, time; from hub.db import owner; owner.take(sys.argv[1]); print('held', flush=True); time.sleep(float(sys.argv[2]))"


def holder(tmp_path: Path, seconds: float) -> subprocess.Popen[str]:
    p = subprocess.Popen([sys.executable, "-c", HOLD, str(tmp_path / "hub.db"), str(seconds)], env=env(tmp_path), stdout=subprocess.PIPE, text=True)  # fmt: skip
    assert p.stdout and p.stdout.readline().strip() == "held"
    return p


def test_the_lock_goes_with_a_killed_hub(tmp_path):
    p = holder(tmp_path, 60)
    p.kill()
    p.wait()
    os.close(owner.take(str(tmp_path / "hub.db"), wait_s=0))


def test_a_start_waits_for_an_old_hub_that_is_slow_to_stop(tmp_path):
    p = holder(tmp_path, 1.5)
    os.close(owner.take(str(tmp_path / "hub.db")))  # the real wait
    p.wait()


def test_a_program_the_hub_starts_does_not_keep_the_lock(tmp_path):
    held = owner.take(str(tmp_path / "hub.db"))
    child = subprocess.Popen(["/bin/sleep", "30"], close_fds=False)
    try:
        os.close(held)
        # Linux lets Popen return a moment before the new program has closed what it must not keep; it sleeps far longer than this
        os.close(owner.take(str(tmp_path / "hub.db"), wait_s=5))
    finally:
        child.kill()
        child.wait()
