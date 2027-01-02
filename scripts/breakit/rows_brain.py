"""Faults of the two Brain services on the copy: crash and freeze, watched by the same launchd and keeper as the live ones."""

from __future__ import annotations

import os
import signal
import sys
import time

from scripts.breakit import copy, rows_neo4j
from scripts.breakit.rows import GREEN, RED, Result, keeper_lines, row, said_since

SERVICES = {"brain-mcp": ("mcp", copy.BRAIN_PORT), "brain-indexer": ("indexer", copy.INDEXER_PORT)}


def answering(c: copy.Copy, name: str) -> bool:
    return (
        c.answer("/healthz", SERVICES[name][1])[0] != 0
    )  # a 503 is an answer, as the keeper takes it


def environment(c: copy.Copy, **settings: str) -> dict[str, str]:
    """What the copy's Brain is started with; its hub token and secret files are made on the way."""
    if "brain" not in c.tokens:
        c.make_token("brain", "agent", "create", "brain-service", "--kind", "sdk_worker", "--tier", "local", "--scopes", "auth:introspect")  # fmt: skip
    secret = c.data / "secrets"
    secret.mkdir(mode=0o700, exist_ok=True)
    for file, value in (("brain_service_token", c.tokens["brain"]), ("neo4j_password", "none")):
        (secret / file).write_text(value)
        (secret / file).chmod(0o600)
    return (
        c.env(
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
        | settings
    )


def ensure(c: copy.Copy, name: str, takeover: str = "practice", **settings: str) -> None:
    if not c.loaded(name):
        env = environment(c, **settings)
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
    rows_neo4j.ensure(c)  # the keeper leaves the Brain alone while its database is not there
    ensure(c, name)
    old, t0, before = c.family(name)[-1], time.time(), len(keeper_lines(c))
    os.kill(old, signal.SIGSTOP)
    try:
        seen = copy.wait_for(
            lambda: any(x.startswith(f"{name}: term") for x in keeper_lines(c)[before:]), 540, 1
        )
        r.detected = (
            f"{seen:.0f} s (keeper: 5 looks, one a minute)"
            if seen is not None
            else "not by the keeper within 540 s"
        )
        took = copy.wait_for(lambda: _again(c, name, old), 120 if seen is not None else 1)
        c.note_family(name)
        r.recovered = f"{time.time() - t0:.0f} s" if took is not None else "not"
        r.says = said_since(c, t0)
        r.note = "; ".join(x.split(" (")[0] for x in keeper_lines(c)[before:])[:200]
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


@row("indexer-loop-dead", "brain-indexer (8711)", "the indexer's loop ends with an error")
def indexer_loop_dead(c: copy.Copy, r: Result) -> None:
    ensure(c, "brain-indexer")
    old, t0 = c.family("brain-indexer")[-1], time.time()
    (c.data / "indexer-loop-dead").write_text("")
    took = copy.wait_for(lambda: _again(c, "brain-indexer", old), 90)
    c.note_family("brain-indexer")
    r.detected = "by the indexer itself: it ends with code 70"
    r.recovered = f"{took:.0f} s" if took is not None else "not within 90 s"
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


def _emptied(c: copy.Copy, r: Result, mode: str, limit: float) -> None:
    """The indexer with five notes of its own, started for this row; the other rows' one comes back after it."""
    held = c.data / "graph-notes"

    def notes() -> int:
        try:
            return int(held.read_text())
        except (OSError, ValueError):
            return -1

    if c.loaded("brain-indexer"):
        c.stop_job("brain-indexer")
    state = c.data / "indexer-emptied.db"
    state.unlink(missing_ok=True)
    held.unlink(missing_ok=True)
    try:
        ensure(c, "brain-indexer", DRILL_NOTES="5", BRAIN_REFILL=mode, BRAIN_POLL_INTERVAL_S="5", BRAIN_STATE_PATH=str(state))  # fmt: skip
        if copy.wait_for(lambda: notes() == 5, 60) is None:
            raise RuntimeError("the copy's indexer never had its five notes")
        t0 = time.time()
        (c.data / "graph-emptied").write_text("")
        if copy.wait_for(lambda: notes() == 0, 10) is None:
            raise RuntimeError("the graph was not emptied")
        took = copy.wait_for(lambda: notes() == 5, limit)
        r.detected = "by the indexer: its own list against the graph, after two polls"
        r.recovered = f"{took:.0f} s, all five notes" if took is not None else f"not within {limit:.0f} s"  # fmt: skip
        r.says = said_since(c, t0)
        r.note = f"BRAIN_REFILL={mode}"
        r.colour = GREEN if took is not None else RED
    finally:
        c.stop_job("brain-indexer")
        (c.data / "graph-emptied").unlink(missing_ok=True)


@row("graph-emptied", "brain-indexer (8711)", "every note gone from the graph")
def graph_emptied(c: copy.Copy, r: Result) -> None:
    _emptied(c, r, "on", 45)


@row("planted-no-refill", "planted check", "the same in practice: must turn red")
def planted_no_refill(c: copy.Copy, r: Result) -> None:
    _emptied(c, r, "practice", 45)


@row(
    "neo4j-gone-brain-mcp",
    "Neo4j",
    "Neo4j gone (its job unloaded, no note) while brain-mcp is fine: is the healthy brain-mcp restarted?",
)
def neo4j_gone(c: copy.Copy, r: Result) -> None:
    rows_neo4j.ensure(c)
    if c.loaded("brain-mcp"):
        c.stop_job("brain-mcp")
    ensure(c, "brain-mcp", DRILL_REAL_PING="1")
    old, before = c.family("brain-mcp")[-1], len(keeper_lines(c))
    c.stop_job("neo4j", note=False)
    t0 = time.time()
    try:
        start = time.time()
        status = c.answer("/healthz", copy.BRAIN_PORT, timeout=60)[0]
        one = time.time() - start
        back = copy.wait_for(rows_neo4j.answering, 480, 5)
        time.sleep(max(0, 420 - (time.time() - t0)))  # longer than brain-mcp's own 5 looks
        lines = keeper_lines(c)[before:]
        touched = [x for x in lines if x.startswith("brain-mcp")]
        same = c.family("brain-mcp")[-1:] == [old]
        r.detected = f"/healthz says {status} after {one:.0f} s; " + "; ".join(
            x.split(" (")[0] for x in lines
        )
        r.recovered = (
            f"Neo4j loaded again after {back:.0f} s" if back is not None else "Neo4j not back"
        ) + ("; brain-mcp left alone" if same and not touched else "; brain-mcp was restarted")
        r.says = said_since(c, t0)
        r.colour = GREEN if back is not None and same and not touched else RED
    finally:
        c.note_family("neo4j")
        c.stop_job("brain-mcp")
