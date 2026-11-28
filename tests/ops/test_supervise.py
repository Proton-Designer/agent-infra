"""BRAIN-MCP-ORPHANS: a deploy stopped brain-mcp's launchd job but left its inner uv and uvicorn running with parent 1."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from ops import health as hl
from ops import supervise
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


def test_ops_run_goes_through_the_supervisor():
    assert SUP.is_file() and supervise.GRACE_S < 20  # before launchd's own ExitTimeOut
    src = (REPO / "ops" / "__main__.py").read_text()
    run = src[src.index("def cmd_run") : src.index("def _indexer_running")]
    assert '"-I", "-S", str(REPO / "ops" / "supervise.py")' in run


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
    flags = argv("brain-mcp", "/usr/bin/uv")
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
  400   399  60000 /x/python -m brain.jarvis_memory read abc
  401   399  60000 /x/python -m brain.write_mcp
"""


def test_memory_counts_each_service_once_and_lists_leftovers_apart():
    procs = hl.parse_ps(PS)
    assert [p.pid for p in hl.orphans(procs)] == [200, 201, 300]
    used = hl.rss_mb(procs)["hub+brain"]
    assert (
        used == 9 + 30
    )  # no uv layers, no leftovers, no one-off CLIs or the librarian's write server


def test_ops_ram_warns_about_leftovers(monkeypatch, capsys):
    from ops.__main__ import main

    monkeypatch.setattr(hl, "processes", lambda: hl.parse_ps(PS))
    assert main(["ram"]) == 0
    out = capsys.readouterr().out
    assert "ok   hub+brain" in out and "WARN orphans" in out and "pids 200 201 300" in out
