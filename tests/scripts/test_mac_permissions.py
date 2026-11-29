"""PERMISSION-PROMPTS A: a missing macOS grant becomes one note to the owner and exit 77, never a hang; the warm-up only raises
dialogs for a person at a terminal; the host build never makes a signing identity itself."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2] / "mac-control"


class Hub(BaseHTTPRequestHandler):
    seen: list[tuple[str, str, dict]] = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append((self.path, self.headers["Authorization"], body))
        self.send_response(201)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


def fake_osascript(tmp: Path, body: str) -> Path:
    p = tmp / "osascript"
    p.write_text("#!/bin/sh\n" + body)
    p.chmod(0o755)
    return p


def osa(tmp: Path, url: str, body: str, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ROOT / "bin" / "osa"), *args],
        input="", capture_output=True, text=True, timeout=30,
        env={"PATH": os.environ["PATH"], "OSA_BINARY": str(fake_osascript(tmp, body)), "HUB_URL": url, "HUB_TOKEN": "t",
             "AGENT_TEAM_AGENT": "eng9", "HUB_PIPELINE_STATE": str(tmp / "state"), **env},
    )  # fmt: skip


@pytest.fixture
def server():
    Hub.seen.clear()
    s = ThreadingHTTPServer(("127.0.0.1", 0), Hub)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{s.server_port}"
    s.shutdown()


DENIED = (
    'echo "execution error: Not authorized to send Apple events to Finder. (-1743)" >&2\nexit 1\n'
)
SCRIPT = ("-e", 'tell application "Finder" to get name')


def test_a_denied_grant_tells_the_owner_once_per_app_and_exits_77(tmp_path, server):
    first = osa(tmp_path, server, DENIED, *SCRIPT)
    again = osa(tmp_path, server, DENIED, *SCRIPT)
    assert first.returncode == 77 == again.returncode and "Ayman told" in first.stderr
    [(path, auth, body)] = Hub.seen
    assert path == "/v1/dm/ayman/messages" and auth == "Bearer t"
    assert body["data"] == {"kind": "mac_permission", "app": "Finder"} and "eng9" in body["body"]
    assert "t" != body["body"] and "-1743" not in body["body"]
    other = osa(tmp_path, server, DENIED, "-e", 'tell application id "com.apple.Notes" to count')
    assert other.returncode == 77 and len(Hub.seen) == 2


def test_no_answer_is_the_same_and_never_hangs(tmp_path, server):
    got = osa(tmp_path, server, "exec sleep 20\n", *SCRIPT, OSA_TIMEOUT_S="1")
    assert got.returncode == 77 and "did not answer" in got.stderr and len(Hub.seen) == 1


def test_success_and_ordinary_errors_pass_through_untouched(tmp_path, server):
    ok = osa(tmp_path, server, "echo hi\n", *SCRIPT)
    bad = osa(tmp_path, server, 'echo "syntax error (-2741)" >&2\nexit 1\n', *SCRIPT)
    assert (ok.returncode, ok.stdout) == (0, "hi\n")
    assert bad.returncode == 1 and "-2741" in bad.stderr and Hub.seen == []


def warmup():
    loader = SourceFileLoader("permissions_warmup", str(ROOT / "scripts" / "permissions-warmup"))
    module = module_from_spec(spec_from_loader(loader.name, loader))  # type: ignore[arg-type]
    loader.exec_module(module)
    return module


def test_the_check_never_asks_and_names_each_state():
    m = warmup()
    asked: list[bool] = []
    codes = {
        "com.apple.finder": 0,
        "com.apple.systemevents": -1743,
        "com.microsoft.edgemac": -1744,
        "com.apple.Safari": -600,
    }

    def probe(bundle: str, ask: bool) -> int:
        asked.append(ask)
        return codes.get(bundle, -5)

    lines = m.report(probe, lambda: False, False)
    assert asked and not any(asked)
    assert [line.split("  ")[-1].strip() for line in lines[:4]] == [
        "granted",
        "denied",
        "not asked",
        "not running (not checked)",
    ]
    assert lines[4].endswith("unknown (-5)") and lines[-1].endswith("not granted")


def test_dialogs_are_only_raised_for_a_person_at_a_terminal():
    got = subprocess.run(
        [sys.executable, str(ROOT / "scripts" / "permissions-warmup"), "--grant"],
        input="yes\n", capture_output=True, text=True, timeout=20,
    )  # fmt: skip
    assert got.returncode in (2, 3) and "granted" not in got.stdout


def test_the_build_asks_for_the_identity_instead_of_making_one(tmp_path):
    build = str(ROOT / "agent-host" / "build.sh")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "AGENT_HOST_IDENTITY": "No Such Identity 123",
    }
    got = subprocess.run(
        ["bash", build, "--out", str(tmp_path)], env=env, capture_output=True, text=True, timeout=60
    )
    assert (
        got.returncode == 3
        and "NEEDS USER" in got.stderr
        and not (tmp_path / "AgentHost.app").exists()
    )
    refused = subprocess.run(
        ["bash", build, "--adhoc"], env=env, capture_output=True, text=True, timeout=30
    )
    assert refused.returncode == 2
    text = (ROOT / "agent-host" / "build.sh").read_text() + (
        ROOT / "agent-host" / "sign-tmux.sh"
    ).read_text()
    assert (
        "create-keychain" not in text
        and "add-trusted-cert" not in text
        and "security import" not in text
    )


def test_an_open_pipe_on_stdin_is_not_waited_for_when_the_script_is_given(tmp_path, server):
    p = subprocess.Popen(
        [sys.executable, str(ROOT / "bin" / "osa"), *SCRIPT],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={"PATH": os.environ["PATH"], "OSA_BINARY": str(fake_osascript(tmp_path, "echo ok\n")), "HUB_URL": server},
    )  # fmt: skip
    try:
        assert p.wait(timeout=10) == 0  # nobody ever closes the pipe
    finally:
        p.kill()


def test_a_script_on_a_pipe_that_never_closes_gives_up_in_time(tmp_path, server):
    p = subprocess.Popen(
        [sys.executable, str(ROOT / "bin" / "osa")],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env={"PATH": os.environ["PATH"], "OSA_BINARY": str(fake_osascript(tmp_path, "echo ok\n")), "HUB_URL": server,
             "OSA_TIMEOUT_S": "1"},
    )  # fmt: skip
    try:
        assert p.wait(timeout=10) == 2
    finally:
        p.kill()


def test_a_new_session_from_the_host_starts_where_it_was_called_from(tmp_path):
    app = tmp_path / "AgentHost.app" / "Contents" / "MacOS"
    app.mkdir(parents=True)
    (app / "AgentHost").write_text("#!/bin/sh\n")
    (app / "AgentHost").chmod(0o755)
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    for name, body in (("open", 'echo "$@"\n'), ("tmux", "exit 0\n")):
        (bin_ / name).write_text("#!/bin/sh\n" + body)
        (bin_ / name).chmod(0o755)
    env = {
        "PATH": f"{bin_}:/usr/bin:/bin",
        "AGENT_HOST_APP": str(tmp_path / "AgentHost.app"),
        "HOME": "/home/me",
    }

    def call(*args: str, cwd: str = str(tmp_path)) -> str:
        return subprocess.run(
            ["bash", str(ROOT / "agent-host" / "agent-host"), *args],
            cwd=cwd, env=env, capture_output=True, text=True, timeout=10, check=True,
        ).stdout.strip()  # fmt: skip

    assert call("new-session", "-d", "-s", "x").endswith(f"new-session -c {tmp_path} -d -s x")
    assert call("new-session", "-c", "/tmp", "-s", "y").endswith("new-session -c /tmp -s y")
    assert call("new", "-s", "z", cwd="/").endswith("new -c /home/me -s z")
    assert call("list-sessions").endswith("list-sessions")
