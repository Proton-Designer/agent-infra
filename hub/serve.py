"""Run the hub under uvicorn the way launchd wants it: `python -m hub.serve --host 127.0.0.1 --port 8700`.

Differences from the plain `uvicorn hub.app:app` CLI (both TASK eng2-hub-reload, after a reload that took ~45 s):
* `timeout_graceful_shutdown` (default 2 s): connections still open at SIGTERM (a held SSE / MCP stream) are cut after 2 s instead of
  holding the shutdown until launchd's SIGKILL;
* a clean stop on SIGTERM/SIGINT exits 0. uvicorn re-raises the captured signal after a graceful shutdown, so the process used to end
  "killed by SIGTERM" (launchd logs that as a crash-like exit); a stop that finished cleanly is a success.
A startup failure still exits non-zero (uvicorn's own sys.exit codes are not touched).

ONE-HUB: before the server starts, it takes the database (hub/db/owner.py) and binds the port itself. When either is another
hub's, it says so, waits, and ends with 75: nothing of the start-up has run then.
"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import socket
import time
from collections.abc import Iterator

import uvicorn

from hub.config import get_settings
from hub.db import owner
from hub.logging import configure_logging

log = logging.getLogger("hub.serve")

DEFAULT_GRACEFUL_S = 2
HOLD_S = 30.0  # before the exit: launchd would otherwise start it again at once
TAKEN = 75  # EX_TEMPFAIL


class Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        with super().capture_signals():
            try:
                yield
            finally:
                self._captured_signals.clear()  # do not re-raise SIGTERM at ourselves after a clean shutdown


def bind(host: str, port: int) -> socket.socket:
    """As uvicorn binds it; OSError when the port is taken."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
    except OSError:
        s.close()
        raise
    return s


def _refuse(why: str) -> int:
    configure_logging()
    log.error("%s: not starting", why)
    time.sleep(HOLD_S)
    return TAKEN


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="hub.serve")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8700)
    p.add_argument("--timeout-graceful-shutdown", type=int, default=DEFAULT_GRACEFUL_S)
    a = p.parse_args(argv)
    if a.host != "127.0.0.1":  # CLAUDE.md: bind to loopback only
        p.error("the hub binds 127.0.0.1 only")
    db_path = get_settings().db_path
    try:
        held = (
            None if db_path == ":memory:" else owner.take(db_path)
        )  # held open until this process ends
        sock = bind(a.host, a.port)
    except owner.Taken as e:
        return _refuse(str(e))
    except OSError as e:
        return _refuse(f"port {a.port} cannot be bound ({e.strerror})")
    cfg = uvicorn.Config(
        "hub.app:app",
        host=a.host,
        port=a.port,
        timeout_graceful_shutdown=a.timeout_graceful_shutdown,
    )
    try:
        Server(cfg).run(sockets=[sock])
    finally:
        sock.close()
        if held is not None:
            os.close(held)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
