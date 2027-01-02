"""THE PUBLIC DOOR (phase 8): the real keeper with a stand-in relay (a local address that answers as the public one would), a
stand-in tailscaled (a job of the drill, which the keeper may really stop) and stand-ins for its client, lsof and the check of
what is published. The real Tailscale, the real address and the internet are not touched."""

from __future__ import annotations

import contextlib
import http.server
import os
import signal
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ops import door
from scripts.breakit import copy, guard, ledger
from scripts.breakit.rows import GREEN, RED, Result, keeper_lines, row, said_since

EVERY_S = 30  # the copy's keeper runs once a minute: every run looks
BEAT_OLD_S = 5  # the stand-in daemon writes its file every second
RELAY_PORT, NOBODY_PORT = 18770, 18771  # two of the drill's own ports


@dataclass
class Door:
    c: copy.Copy
    beat: Path
    on: str
    base: str = ""
    tools: dict[str, str] = field(
        default_factory=dict
    )  # the stand-ins, as the keeper's settings name them
    shut: bool = False
    offline: bool = False

    def alive(self) -> bool:
        try:
            return time.time() - self.beat.stat().st_mtime < BEAT_OLD_S
        except OSError:
            return False

    def pid(self) -> int | None:
        return self.c.pid("tailscaled")

    def words(self) -> str:
        try:
            return (self.c.data / "run" / "say" / "keeper-door.txt").read_text().strip()
        except OSError:
            return ""

    def keeper(self) -> None:
        """The copy's keeper again, with the stand-ins in place of the real things."""
        self.c.stop_job("keeper")
        env = self.c.env(
            HUB_KEEPER_ON=self.on,
            KEEPER_PYTHONS=sys.executable,
            HUB_PUBLIC_BASE_URL=self.base,
            DOOR_EVERY_S=str(EVERY_S),
            # "no internet": a port nobody listens on (an address that answers at all is "internet")
            DOOR_INTERNET=f"http://127.0.0.1:{NOBODY_PORT}"
            if self.offline
            else f"{self.base}/internet",
            DOOR_LOCAL=f"{self.base}/local",
            **self.tools,
        )
        self.c.start_job(
            "keeper", ["/bin/bash", str(self.c.repo / "scripts" / "keeper.sh")], env, every=60
        )


def _script(path: Path, body: str) -> str:
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


@contextlib.contextmanager
def stand_ins(c: copy.Copy, on: str) -> Iterator[Door]:
    d = Door(c, c.root / "state" / "door-beat", on)

    class Relay(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path == "/internet":
                self.send_response(502 if d.offline else 200)
                self.end_headers()
                return
            if self.path == "/local":
                self.send_response(401)
            else:  # the public address: through the daemon, as the real one
                self.send_response(401 if d.alive() and not d.shut and not d.offline else 502)
            self.end_headers()

        def log_message(self, *a):
            pass

    guard.port(NOBODY_PORT, free=True)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", guard.port(RELAY_PORT, free=True)), Relay
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    d.base = f"http://127.0.0.1:{RELAY_PORT}"
    folder = c.root / "bin"
    cli = _script(
        folder / "ts",
        f'[ $(( $(date +%s) - $(stat -f %m "{d.beat}") )) -lt {BEAT_OLD_S} ] || exec sleep 30\n'
        'echo \'{"BackendState":"Running"}\'\n',
    )
    d.tools = {
        "TAILSCALE_BIN": cli,
        "DOOR_EXPOSE": _script(folder / "expose-check", "exit 0\n"),
        "DOOR_LSOF": _script(folder / "door-lsof", "exit 1\n"),
    }
    # it handles TERM itself, as tailscaled does: frozen, it then needs the KILL (a bare shell ends on TERM even frozen)
    loop = f'trap "exit 0" TERM; while :; do touch "{d.beat}"; sleep 1; done'
    c.start_job("tailscaled", ["/bin/sh", "-c", loop], c.env())
    (c.data / "run" / "door.json").unlink(missing_ok=True)
    try:
        if copy.wait_for(d.alive, 30, 1) is None:
            raise RuntimeError("the stand-in tailscaled did not start")
        yield d
    finally:
        c.stop_job("keeper")
        c.stop_job("tailscaled")
        server.shutdown()
        server.server_close()
        (c.data / "run" / "say" / "keeper-door.txt").unlink(missing_ok=True)
        c.start_keeper()


def _door_lines(c: copy.Copy, before: int) -> str:
    got = [x for x in keeper_lines(c)[before:] if x.startswith("door:")]
    return "; ".join(got)[:260] or "no line"


def _shut(c: copy.Copy, r: Result, on: str) -> None:
    with stand_ins(c, on) as d:
        first, before, t0 = d.pid(), len(keeper_lines(c)), time.time()
        d.shut = True
        d.keeper()
        restarted = copy.wait_for(lambda: d.pid() not in (None, first), 360, 3)
        told = (
            None
            if restarted is None
            else copy.wait_for(lambda: d.words() == door.SHUT_TEXT, 240, 3)
        )
        time.sleep(90)  # no second restart within the hour
        second = d.pid()
        # the heartbeat has passed the sentence on: this copy's hub does not collect, so the file waits there
        handed = any((c.data / "heartbeat" / "tell").glob("*.keeper-door"))
        d.shut = False
        taken_back = copy.wait_for(lambda: d.words() == "", 180, 3)
        r.detected = _door_lines(c, before)
        r.recovered = (
            f"restarted {'never' if restarted is None else f'after {restarted:.0f} s'}, told: {told is not None}, "
            f"passed to the hub: {handed}, pid kept after: {second == d.pid()}, "
            f"taken back when open: {taken_back is not None}"
        )
        r.says = said_since(c, t0)
        good = (
            restarted is not None
            and told is not None
            and handed
            and second == d.pid()
            and taken_back is not None
        )
        r.colour = GREEN if good else RED


@row(
    "door-shut",
    "public door",
    "everything on the Mini answers and the public address still does not",
)
def door_shut(c: copy.Copy, r: Result) -> None:
    _shut(c, r, f"{copy.KEEPER_ON},tailscaled")


@row(
    "planted-door",
    "planted check",
    "the same shut door with tailscaled not named (practice): no restart, so this row must turn red",
)
def planted_door(c: copy.Copy, r: Result) -> None:
    _shut(c, r, copy.KEEPER_ON)


@row("tailscaled-hang", "public door", "tailscaled frozen (SIGSTOP)")
def tailscaled_hang(c: copy.Copy, r: Result) -> None:
    with stand_ins(c, f"{copy.KEEPER_ON},tailscaled") as d:
        first, before, t0 = d.pid(), len(keeper_lines(c)), time.time()
        d.keeper()
        assert first
        os.kill(first, signal.SIGSTOP)
        try:
            back = copy.wait_for(lambda: d.pid() not in (None, first) and d.alive(), 480, 3)
        finally:
            if ledger.started_at(first) is not None:
                os.kill(first, signal.SIGCONT)
        time.sleep(90)
        lines = _door_lines(c, before)
        r.detected = lines
        r.recovered = (
            "not within 480 s"
            if back is None
            else f"{back:.0f} s, another process; words left: {d.words()!r}"
        )
        r.says = said_since(c, t0)
        r.colour = GREEN if back is not None and "kill" in lines and not d.words() else RED


@row(
    "no-internet",
    "public door",
    "no internet: the public address and both test addresses do not answer",
)
def no_internet(c: copy.Copy, r: Result) -> None:
    with stand_ins(c, f"{copy.KEEPER_ON},tailscaled") as d:
        first, before, t0 = d.pid(), len(keeper_lines(c)), time.time()
        d.offline = True
        d.keeper()
        noted = copy.wait_for(lambda: "no internet" in _door_lines(c, before), 420, 3)
        time.sleep(150)  # more looks: still nothing restarted and nothing said
        r.detected = _door_lines(c, before)
        r.recovered = (
            f"noted {'never' if noted is None else f'after {noted:.0f} s'}; the same tailscaled: {d.pid() == first}; "
            f"words: {d.words()!r}"
        )
        r.says = said_since(c, t0)
        r.colour = GREEN if noted is not None and d.pid() == first and not d.words() else RED
