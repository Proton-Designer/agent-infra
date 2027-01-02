"""A hub reload must be quick and clean (eng2-hub-reload): the public server's stop() used to wait 10 s for held streams and raise
TimeoutError ("Application shutdown failed", exit 3), then launchd's 30 s ThrottleInterval delayed the restart (~45 s in all)."""

from __future__ import annotations

import asyncio
import os
import re
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from hub.public import server as pubserver

ROOT = Path(__file__).resolve().parents[2]


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


async def held_stream_app(
    scope, receive, send
):  # an endless response that ignores the shutdown (like a held MCP stream)
    if scope["type"] != "http":
        return
    await send(
        {
            "type": "http.response.start",
            "status": 200,
            "headers": [(b"content-type", b"text/event-stream")],
        }
    )
    while True:
        await send({"type": "http.response.body", "body": b": ping\n\n", "more_body": True})
        await asyncio.sleep(0.2)


async def open_stream(port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    r, w = await asyncio.open_connection("127.0.0.1", port)
    w.write(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")
    await w.drain()
    assert b"200 OK" in await asyncio.wait_for(r.readuntil(b"\r\n"), 3)
    return r, w


@pytest.mark.serial
async def test_stop_returns_quickly_with_a_held_stream_and_never_raises():
    port = free_port()
    server, task = await pubserver.start(held_stream_app, port)
    for _ in range(50):
        if server.started:
            break
        await asyncio.sleep(0.05)
    _r, w = await open_stream(port)
    t = time.monotonic()
    await pubserver.stop(server, task)  # used to raise TimeoutError after 10 s
    took = time.monotonic() - t
    assert took < 2.5, took
    assert task.done()
    w.close()


@pytest.mark.serial
async def test_stop_is_quiet_when_nothing_is_connected():
    port = free_port()
    server, task = await pubserver.start(held_stream_app, port)
    for _ in range(50):
        if server.started:
            break
        await asyncio.sleep(0.05)
    t = time.monotonic()
    await pubserver.stop(server, task)
    assert time.monotonic() - t < 1.0 and task.done()


async def test_stop_survives_a_server_that_failed_to_start():
    async def boom() -> None:
        raise RuntimeError("serve failed")

    task = asyncio.create_task(boom())
    await asyncio.sleep(0)
    server = pubserver._Server(
        pubserver.uvicorn.Config(held_stream_app, port=free_port(), lifespan="off")
    )
    await pubserver.stop(server, task)  # must not raise


@pytest.mark.serial
def test_a_real_hub_stops_cleanly_in_under_two_seconds_with_exit_zero(tmp_path):
    """The whole path on a scratch instance: `python -m hub.serve` with the public endpoint on and a held SSE stream, then SIGTERM
    (what launchd sends): fast, exit 0 (uvicorn used to re-raise the signal: 'killed by SIGTERM')."""
    main, pub = free_port(), free_port()
    env = {
        **os.environ,
        "HUB_DB_PATH": str(tmp_path / "hub.db"),
        "HUB_PORT": str(main),
        "HUB_PUBLIC_ENABLED": "1",
        "HUB_PUBLIC_PORT": str(pub),
        "HUB_PUBLIC_BASE_URL": "https://scratch.example.test",
        "PYTHONPATH": str(ROOT),
    }
    init = subprocess.run(
        [sys.executable, "-m", "hub", "init"],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    token = re.search(r"(?:token|Token)\W+([A-Za-z0-9_\-.]{20,})", init).group(1)  # type: ignore[union-attr]
    p = subprocess.Popen(
        [sys.executable, "-m", "hub.serve", "--host", "127.0.0.1", "--port", str(main)],
        env=env,
        cwd=tmp_path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        for _ in range(150):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{main}/healthz", timeout=1)
                break
            except OSError:
                assert p.poll() is None, p.stdout.read()  # type: ignore[union-attr]
                time.sleep(0.2)
        s = socket.create_connection(("127.0.0.1", main))
        s.sendall(
            f"GET /v1/stream HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer {token}\r\nAccept: text/event-stream\r\n\r\n".encode()
        )
        assert b"200 OK" in s.recv(200)
        t = time.monotonic()
        p.send_signal(signal.SIGTERM)
        rc = p.wait(15)
        took = time.monotonic() - t
        out = p.stdout.read()  # type: ignore[union-attr]
        assert rc == 0, (rc, out[-800:])
        assert took < 2.0, took
        assert "Application shutdown failed" not in out and "hub stopped" in out
        s.close()
    finally:
        if p.poll() is None:
            p.kill()


def test_serve_refuses_a_non_loopback_host():
    from hub.serve import main

    with pytest.raises(SystemExit):
        main(["--host", "0.0.0.0"])


@pytest.mark.guard
def test_prod_plist_throttle_is_ten_seconds_and_hub_runs_through_hub_serve():
    tmpl = (ROOT / "integrations/launchd/prod/service.plist.tmpl").read_text()
    assert re.search(
        r"<key>ThrottleInterval</key>\s*<integer>10</integer>", tmpl
    )  # crash-loop protection kept, no 30 s wait
    from ops.config import argv

    a = argv("hub", "/usr/bin/uv")
    assert a[-5:] == ["-m", "hub.serve", "--host", "127.0.0.1", "--port"] or "hub.serve" in a
    assert a[a.index("--host") + 1] == "127.0.0.1"
