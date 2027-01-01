"""Stand-ins of the drill for what the copy cannot run for real. `ollama`: answers its address as the local model does.
`librarian` / `resources`: leave that service's sign of life, as the real program does (never the real resource manager, which
acts on the Mac). `night <seconds>`: the work of a nightly job, light on purpose: writes and reads its own file, asks the copy's
hub how it is. Only the drill runs this."""

from __future__ import annotations

import contextlib
import http.server
import os
import sys
import time
import urllib.request
from pathlib import Path

from ops import beats
from scripts.breakit import guard

OLLAMA_PORT = 18799
PARTS = {"librarian": "ensure", "resources": "watch"}
EVERY_S = 5.0


class Version(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"version": "drill"}')

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        pass


def sign(service: str) -> None:
    beats.start(service, [PARTS[service]])
    while True:
        time.sleep(EVERY_S)
        beats.beat(service, PARTS[service])


def night(seconds: float) -> None:
    own = Path(os.environ["TMPDIR"]) / f"night-{os.getpid()}"
    url = guard.url(f"http://127.0.0.1:{os.environ['HUB_PORT']}/readyz")
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        own.write_bytes(os.urandom(4 * 2**20))
        own.read_bytes()
        own.unlink()
        with contextlib.suppress(OSError):
            urllib.request.urlopen(url, timeout=5).close()  # noqa: S310 (checked just above)
        time.sleep(1)


def main(argv: list[str]) -> None:
    if argv[0] == "ollama":
        http.server.ThreadingHTTPServer(
            ("127.0.0.1", guard.port(OLLAMA_PORT, free=True)), Version
        ).serve_forever()
    elif argv[0] == "night":
        night(float(argv[1]))
    else:
        sign(argv[0])


if __name__ == "__main__":
    main(sys.argv[1:])
