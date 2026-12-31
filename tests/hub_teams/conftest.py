from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest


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
    env = {k: v for k, v in os.environ.items() if k != "TMUX"} | {"TMUX_TMPDIR": folder}
    subprocess.run(["tmux", "kill-server"], capture_output=True, env=env)
    shutil.rmtree(folder, ignore_errors=True)
