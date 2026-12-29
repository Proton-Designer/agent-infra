"""The stand-in claude of the engine tests does not outlive the test run that started it (TEST-DISK: a killed run left four of them
running for 11 hours, holding its temp folders)."""

import os
import subprocess
import sys
from pathlib import Path

FAKE = Path(__file__).parent / "fake_claude.py"


def start(tmp_path, owner: int) -> subprocess.Popen:
    env = {**os.environ, "AGENT_TEAM_DIR": str(tmp_path), "AGENT_TEAM_AGENT": "a", "FAKE_OWNER": str(owner)}  # fmt: skip
    return subprocess.Popen([sys.executable, str(FAKE)], env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)  # fmt: skip


def test_it_ends_when_its_test_process_is_gone(tmp_path):
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait(20)
    fake = start(tmp_path, gone.pid)
    try:
        assert fake.wait(20) == 0  # its input stays open: only the missing owner ends it
    finally:
        fake.kill()


def test_it_stays_while_its_test_process_lives(tmp_path):
    fake = start(tmp_path, os.getpid())
    try:
        assert fake.stdin is not None
        fake.stdin.write(b"quit\n")  # it was still there to read this
        fake.stdin.close()
        assert fake.wait(20) == 0
        assert (tmp_path / "messages-a.log").read_text() == "quit\n"
    finally:
        fake.kill()
