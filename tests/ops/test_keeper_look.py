"""What the keeper sees (ops/keeper_look.py), with real sockets on this machine and a made-up launchctl."""

from __future__ import annotations

import ast
import http.server
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from hub_teams.resources import store
from ops import keeper_look as kl
from ops.keeper_table import TABLE


@pytest.fixture
def server():
    """serve(status, body) -> its address."""
    running = []

    def serve(status: int, body: str) -> str:
        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status)
                self.end_headers()
                self.wfile.write(body.encode())

            def log_message(self, *a):
                pass

        s = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=s.serve_forever, daemon=True).start()
        running.append(s)
        return f"http://127.0.0.1:{s.server_port}/x"

    yield serve
    for s in running:
        s.shutdown()
        s.server_close()


@pytest.fixture
def frozen():
    """A port that takes connections and never says a word, as a stopped process's does."""
    s = socket.create_server(("127.0.0.1", 0))
    yield s.getsockname()[1]
    s.close()


def launchctl(tmp_path, monkeypatch, out="", err="", code=0):
    p = tmp_path / "launchctl"
    (tmp_path / "out").write_text(out)
    (tmp_path / "err").write_text(err)
    p.write_text(f'#!/bin/sh\ncat "{tmp_path}/out"; cat "{tmp_path}/err" >&2; exit {code}\n')
    p.chmod(0o755)
    monkeypatch.setenv("LAUNCHCTL", str(p))


def test_any_answer_is_alive_and_an_ended_loop_is_said(server, monkeypatch):
    monkeypatch.setenv("KEEPER_ASK_BRAIN_MCP", server(503, "{}"))
    assert kl.question("brain-mcp") == (True, "silent")
    late = {"late": [{"part": "rules", "ended": False}, {"part": "a", "ended": True}]}
    monkeypatch.setenv("KEEPER_ASK_HUB", server(503, json.dumps(late)))
    assert kl.question("hub") == (False, "loop")
    late["late"].pop()
    monkeypatch.setenv("KEEPER_ASK_HUB", server(503, json.dumps(late)))
    assert kl.question("hub") == (True, "silent")
    monkeypatch.setenv("KEEPER_ASK_HUB", server(200, "<html>"))
    assert kl.question("hub") == (True, "silent")


def test_a_port_that_connects_and_says_nothing_is_silent(frozen, monkeypatch):
    monkeypatch.setattr(kl, "LIMIT_S", 0.3)
    assert kl.web(f"http://127.0.0.1:{frozen}/", 0.3) is None
    assert kl.bolt("127.0.0.1", frozen, 0.3) is False
    with socket.create_server(("127.0.0.1", 0)) as s:
        nobody = s.getsockname()[1]
    assert kl.web(f"http://127.0.0.1:{nobody}/", 0.3) is None
    assert kl.bolt("127.0.0.1", nobody, 0.3) is False


def test_neo4j_must_answer_the_greeting_and_on_the_web(server, frozen, monkeypatch):
    s = socket.create_server(("127.0.0.1", 0))
    heard = []

    def speak():
        for _ in range(2):
            con, _ = s.accept()
            with con:
                heard.append(con.recv(64))
                con.sendall(bytes.fromhex("00000405"))

    threading.Thread(target=speak, daemon=True).start()
    bolt, web = f"bolt://127.0.0.1:{s.getsockname()[1]}", server(200, "{}")
    monkeypatch.setenv("KEEPER_ASK_NEO4J", f"{bolt} {web}")
    assert kl.question("neo4j") == (True, "silent")
    assert len(heard[0]) == 20
    with socket.create_server(("127.0.0.1", 0)) as gone:
        nobody = gone.getsockname()[1]
    monkeypatch.setenv("KEEPER_ASK_NEO4J", f"{bolt} http://127.0.0.1:{nobody}/")
    assert kl.question("neo4j") == (False, "silent")
    s.close()


@pytest.mark.parametrize(
    ("out", "err", "code", "says"),
    [
        ("\tstate = running\n\tpid = 4711\n\tlast exit code = 1\n", "", 0, (True, 4711)),
        ("\tstate = spawn scheduled\n", "", 0, (True, 0)),
        ("", 'Bad request.\nCould not find service "x" in domain for user gui: 501\n', 113, (False, 0)),
        ("", "Input/output error", 5, (None, 0)),
    ],
)  # fmt: skip
def test_what_launchctl_says(tmp_path, monkeypatch, out, err, code, says):
    launchctl(tmp_path, monkeypatch, out, err, code)
    assert kl.job("x") == says


def test_no_launchctl_is_no_opinion(monkeypatch):
    monkeypatch.setenv("LAUNCHCTL", "/nowhere/launchctl")
    assert kl.job("x") == (None, 0)


def test_all_at_once_and_whoever_hangs_is_left_behind(tmp_path, monkeypatch):
    monkeypatch.setattr(kl, "ALL_S", 0.5)
    monkeypatch.setattr(kl, "job", lambda label: (True, 7))
    monkeypatch.setattr(
        kl, "question", lambda name: time.sleep(5 if name == "hub" else 0.2) or (True, "silent")
    )
    (tmp_path / f"{TABLE[0].label}.plist").write_text("")
    start = time.monotonic()
    got = kl.look_at_all(TABLE, str(tmp_path))
    assert time.monotonic() - start < 2 and set(got) == {s.name for s in TABLE} - {"hub"}
    assert got["neo4j"].installed and not got["ollama"].installed and got["neo4j"].pid == 7


def test_boot_age_and_danger(tmp_path, monkeypatch):
    sysctl = tmp_path / "sysctl"
    sysctl.write_text("#!/bin/sh\necho '{ sec = 1000, usec = 5 } Wed Nov 25 16:23:43 2026'\n")
    sysctl.chmod(0o755)
    monkeypatch.setenv("SYSCTL", str(sysctl))
    assert kl.boot_age(1600.0) == 600.0
    monkeypatch.setenv("SYSCTL", "/nowhere")
    assert kl.boot_age(1600.0) == 0.0  # not known: as if it had just started
    monkeypatch.setenv("TEAMS_STATE_DIR", str(tmp_path))
    assert kl.danger(time.time()) is False
    # as the resources program itself writes it
    for name, says in (("tight", False), ("danger", True)):
        doc = {"at": "x", "level": {"name": name, "since": "x", "why": "x"}}
        (tmp_path / store.FILE).write_text(store.dump(doc))
        assert kl.danger(time.time() + 1) is says
    assert kl.danger(time.time() + 600) is False  # an old word
    (tmp_path / store.FILE).write_text("[]")
    assert kl.danger(time.time() + 1) is False


def test_it_is_written_for_the_oldest_python_it_may_meet():
    ast.parse(Path(kl.__file__).read_text(), feature_version=(3, 9))
