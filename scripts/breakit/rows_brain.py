"""Faults of the two Brain services on the copy: crash and freeze, watched by the same launchd and watchdog as the live ones."""

from __future__ import annotations

import os
import signal
import sys
import time

from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, row, said_since, watchdog_lines

SERVICES = {"brain-mcp": ("mcp", copy.BRAIN_PORT), "brain-indexer": ("indexer", copy.INDEXER_PORT)}


def answering(c: copy.Copy, name: str) -> bool:
    return (
        c.answer("/healthz", SERVICES[name][1])[0] != 0
    )  # a 503 is an answer, as the watchdog takes it


def ensure(c: copy.Copy, name: str, takeover: str = "practice", **settings: str) -> None:
    if not c.loaded(name):
        if "brain" not in c.tokens:
            c.make_token("brain", "agent", "create", "brain-service", "--kind", "sdk_worker", "--tier", "local", "--scopes", "auth:introspect")  # fmt: skip
        secret = c.data / "secrets"
        secret.mkdir(mode=0o700, exist_ok=True)
        for file, value in (("brain_service_token", c.tokens["brain"]), ("neo4j_password", "none")):
            (secret / file).write_text(value)
            (secret / file).chmod(0o600)
        env = c.env(
            BRAIN_HOST="127.0.0.1",
            BRAIN_PORT=str(copy.BRAIN_PORT),
            BRAIN_HEALTHZ_HOST="127.0.0.1",
            BRAIN_HEALTHZ_PORT=str(copy.INDEXER_PORT),
            BRAIN_HUB_URL=f"http://127.0.0.1:{copy.HUB_PORT}",
            BRAIN_SERVICE_TOKEN_FILE=str(secret / "brain_service_token"),
            BRAIN_NEO4J_PASSWORD_FILE=str(secret / "neo4j_password"),
            BRAIN_STATE_PATH=str(c.data / "indexer.db"),
            BRAIN_ROOT_FOLDER_ID="drill",
            **settings,
            NEO4J_URI="bolt://127.0.0.1:18787",
            BRAIN_NEO4J_URI="bolt://127.0.0.1:18787",
        )
        command = [sys.executable, "-m", "scripts.breakit.brainrun", SERVICES[name][0]]
        c.start_job(name, copy.chain(c.repo, command, name, c.data, takeover), env)
    if copy.wait_for(lambda: answering(c, name), 90) is None:
        raise RuntimeError(f"the copy's {name} does not answer (see {c.logs / (name + '.log')})")
    c.note_family(name)


def _again(c: copy.Copy, name: str, old: int) -> bool:
    return (
        c.family(name)[-1:] not in ([], [old])
        and copy.ledger.started_at(old) is None
        and answering(c, name)
    )


def _crash(c: copy.Copy, r: Result, name: str) -> None:
    ensure(c, name)
    old, t0 = c.family(name)[-1], time.time()
    os.kill(old, signal.SIGKILL)
    took = copy.wait_for(lambda: _again(c, name, old), 90)
    c.note_family(name)
    r.detected = "at once (launchd sees the exit)"
    r.recovered = f"{took:.0f} s" if took is not None else "not within 90 s"
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


def _hang(c: copy.Copy, r: Result, name: str) -> None:
    ensure(c, name)
    old, t0, before = c.family(name)[-1], time.time(), len(watchdog_lines(c))
    os.kill(old, signal.SIGSTOP)
    try:
        seen = copy.wait_for(
            lambda: any(f"restarting {name}" in x for x in watchdog_lines(c)[before:]), 480, 1
        )
        r.detected = (
            f"{seen:.0f} s (watchdog: 5 checks, one a minute)"
            if seen is not None
            else "not by the watchdog within 480 s"
        )
        took = copy.wait_for(lambda: _again(c, name, old), 60 if seen is not None else 1)
        c.note_family(name)
        r.recovered = f"{time.time() - t0:.0f} s" if took is not None else "not"
        r.says = said_since(c, t0)
        r.colour = GREEN if took is not None else RED
    finally:
        if copy.ledger.started_at(old) is not None:
            os.kill(old, signal.SIGCONT)


@row("brain-mcp-crash", "brain-mcp (8710)", "kill -9 of brain-mcp")
def mcp_crash(c: copy.Copy, r: Result) -> None:
    _crash(c, r, "brain-mcp")


@row("brain-mcp-hang", "brain-mcp (8710)", "brain-mcp frozen (SIGSTOP)")
def mcp_hang(c: copy.Copy, r: Result) -> None:
    _hang(c, r, "brain-mcp")


@row("indexer-crash", "brain-indexer (8711)", "kill -9 of the indexer")
def indexer_crash(c: copy.Copy, r: Result) -> None:
    _crash(c, r, "brain-indexer")


@row("indexer-hang", "brain-indexer (8711)", "the indexer frozen (SIGSTOP)")
def indexer_hang(c: copy.Copy, r: Result) -> None:
    _hang(c, r, "brain-indexer")


@row(
    "neo4j-gone-brain-mcp",
    "Neo4j",
    "Neo4j gone while brain-mcp itself is fine: does the watchdog restart the healthy brain-mcp?",
)
def neo4j_gone(c: copy.Copy, r: Result) -> None:
    if c.loaded("neo4j"):
        c.stop_job("neo4j")
    if c.loaded("brain-mcp"):
        c.stop_job("brain-mcp")
    ensure_slow = {"DRILL_REAL_PING": "1"}
    try:
        ensure(c, "brain-mcp", **ensure_slow)
    except RuntimeError:  # it does not answer within the drill's short look: the point of this row
        c.note_family("brain-mcp")
    t0, before = time.time(), len(watchdog_lines(c))
    status = 0

    def answers() -> bool:
        nonlocal status
        status = c.answer("/healthz", copy.BRAIN_PORT, timeout=60)[0]
        return status != 0

    took = copy.wait_for(answers, 90, 1)
    start = time.time()
    answers()
    one = time.time() - start
    seen = copy.wait_for(
        lambda: any("restarting brain-mcp" in x for x in watchdog_lines(c)[before:]), 480, 5
    )
    r.detected = (
        f"/healthz says {status} after {one:.0f} s; the watchdog waits 10 s and the heartbeat 5 s"
    )
    r.recovered = (
        f"the watchdog restarts the healthy brain-mcp after {time.time() - t0:.0f} s, and again every 5 checks"
        if seen is not None
        else "brain-mcp is left alone, as a service that answers"
    )
    r.says = said_since(c, t0)
    r.colour = RED if seen is not None else GREEN
    if took is None:
        r.note = "no answer at all within 90 s"
    c.stop_job("brain-mcp")
