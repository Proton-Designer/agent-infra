from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest


def on_server(folder: str, *command: str) -> list[str]:
    """A tmux command for the server of this folder and no other. By its socket: with TMUX_TMPDIR alone tmux takes the shared server
    when the folder is gone, and a `kill-server` there ends every running team."""
    return ["tmux", "-S", str(Path(folder) / f"tmux-{os.getuid()}" / "default"), *command]


@pytest.fixture(autouse=True)
def no_session_of_the_one_who_runs_this(monkeypatch):
    """A team member that runs the tests has its own session id in its environment, and a launch.sh takes that before the one written in it."""
    for name in ("TEAM_SESSION_ID", "TEAM_NEW_SESSION"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def own_server(monkeypatch):
    """Every `tmux` of this test goes to a server of its own. On the shared one the real teams live, and between two tests of the other
    workers it can end (it does when its last session goes), taking a session that is just being made with it."""
    if Path(os.environ.get("TMUX_TMPDIR", "")).name.startswith("tx"):
        yield  # the module has given it one already (test_typing_repro)
        return
    folder = tempfile.mkdtemp(prefix="tx")  # short: a socket path has a limit
    monkeypatch.setenv("TMUX_TMPDIR", folder)
    monkeypatch.delenv("TMUX", raising=False)  # else tmux goes to the server this shell sits in
    yield
    subprocess.run(on_server(folder, "kill-server"), capture_output=True)
    for sock in (Path(folder) / f"tmux-{os.getuid()}").glob("*"):  # a team's own server too
        subprocess.run(["tmux", "-S", str(sock), "kill-server"], capture_output=True)
    shutil.rmtree(folder, ignore_errors=True)
