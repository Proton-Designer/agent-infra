"""Run the hub under uvicorn the way launchd wants it: `python -m hub.serve --host 127.0.0.1 --port 8700`.

Differences from the plain `uvicorn hub.app:app` CLI (both TASK eng2-hub-reload, after a reload that took ~45 s):
* `timeout_graceful_shutdown` (default 2 s): connections still open at SIGTERM (a held SSE / MCP stream) are cut after 2 s instead of
  holding the shutdown until launchd's SIGKILL;
* a clean stop on SIGTERM/SIGINT exits 0. uvicorn re-raises the captured signal after a graceful shutdown, so the process used to end
  "killed by SIGTERM" (launchd logs that as a crash-like exit); a stop that finished cleanly is a success.
A startup failure still exits non-zero (uvicorn's own sys.exit codes are not touched).
"""

from __future__ import annotations

import argparse
import contextlib
from collections.abc import Iterator

import uvicorn

DEFAULT_GRACEFUL_S = 2


class Server(uvicorn.Server):
    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        with super().capture_signals():
            try:
                yield
            finally:
                self._captured_signals.clear()  # do not re-raise SIGTERM at ourselves after a clean shutdown


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="hub.serve")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8700)
    p.add_argument("--timeout-graceful-shutdown", type=int, default=DEFAULT_GRACEFUL_S)
    a = p.parse_args(argv)
    if a.host != "127.0.0.1":  # CLAUDE.md: bind to loopback only
        p.error("the hub binds 127.0.0.1 only")
    cfg = uvicorn.Config(
        "hub.app:app",
        host=a.host,
        port=a.port,
        timeout_graceful_shutdown=a.timeout_graceful_shutdown,
    )
    Server(cfg).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
