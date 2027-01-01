"""DEPLOY-LOCK: one deploy at a time; a killed one does not keep the next out; older code's folder still counts while young."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from ops import hold

TOOL = str(Path(hold.__file__))


def start(data: Path, script: str) -> subprocess.Popen:
    cmd = [sys.executable, "-I", "-S", TOOL, "run", str(data), "--", "bash", "-c", script]
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def wait_for(path: Path) -> None:
    end = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < end, f"{path} never came"
        time.sleep(0.02)


def test_the_child_runs_under_the_lock_and_its_answer_comes_back(tmp_path):
    seen = tmp_path / "seen"
    p = start(tmp_path, f'[ "$AGENT_INFRA_HELD" = "$PPID" ] && : > "{seen}"; read -t 20 _ <"{tmp_path}/go"; exit 7')  # fmt: skip
    os.mkfifo(tmp_path / "go")
    wait_for(seen)
    assert hold.deploying(str(tmp_path))
    second = start(tmp_path, "echo never")
    out, err = second.communicate(timeout=30)
    assert second.returncode == 75 and out == "" and "another deploy is running" in err
    (tmp_path / "go").write_text("\n")
    p.communicate(timeout=30)
    assert p.returncode == 7 and not hold.deploying(str(tmp_path))


def test_a_killed_holder_leaves_no_lock(tmp_path):
    seen = tmp_path / "seen"
    p = start(
        tmp_path, f'echo $$ > "{seen}.new"; mv "{seen}.new" "{seen}"; sleep 30 >/dev/null 2>&1'
    )
    wait_for(seen)
    os.kill(p.pid, signal.SIGKILL)
    p.wait(timeout=30)
    try:
        assert not hold.deploying(str(tmp_path))  # nothing the deploy started has the lock
    finally:
        os.kill(int(seen.read_text()), signal.SIGKILL)  # the shell this test started


def test_a_signal_reaches_the_deploy_and_the_lock_waits_for_it(tmp_path):
    seen, done = tmp_path / "seen", tmp_path / "done"
    p = start(
        tmp_path,
        f'trap \'kill $s; : > "{done}"; exit 3\' TERM; sleep 30 & s=$!; : > "{seen}"; wait',
    )
    wait_for(seen)
    p.send_signal(signal.SIGTERM)
    p.communicate(timeout=30)
    assert p.returncode == 3 and done.exists()


def test_the_old_folder_counts_while_it_is_young_and_is_not_ours(tmp_path):
    data = str(tmp_path)
    old = tmp_path / "deploy.lock"
    assert not hold.deploying(data)
    old.mkdir()
    assert hold.deploying(data)
    past = time.time() - 2 * 3600
    os.utime(old, (past, past))
    assert not hold.deploying(data)
    (old / "ours").write_text("")  # this code's deploy made it: the lock alone decides
    assert not hold.deploying(data)


def test_a_held_lock_stops_counting_for_the_watchdog_after_its_time(tmp_path):
    fd = hold.take(str(tmp_path))
    assert fd is not None
    try:
        past = time.time() - 2 * 3600
        os.utime(hold.lock_file(str(tmp_path)), (past, past))
        assert hold.deploying(str(tmp_path)) and not hold.deploying(str(tmp_path), max_min=60)
    finally:
        os.close(fd)
