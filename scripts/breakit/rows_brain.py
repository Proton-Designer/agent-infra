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


def ensure(c: copy.Copy, name: str, takeover: str = "practice") -> None:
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
