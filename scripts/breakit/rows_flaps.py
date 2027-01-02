"""PHASE 5: a hub that does not stay up, and a clock that jumps."""

from __future__ import annotations

import os
import signal
import sys
import time
from collections.abc import Callable

from scripts.breakit import copy, rows_brain, rows_neo4j, rows_node, rows_tell, team
from scripts.breakit.rows import GREEN, RED, Result, keeper_lines, row, said_since, service_pid

SAID = "keeps restarting"


def _dies(c: copy.Copy, r: Result, after_s: int, limit_s: float) -> None:
    """Every start of the hub ends itself `after_s` seconds later, until the file is taken away."""
    fault = c.root / "state" / "die"
    before, t0 = len(keeper_lines(c)), time.time()
    fault.write_text(str(after_s))
    try:
        os.kill(service_pid(c), signal.SIGKILL)  # the next start reads it

        def told() -> bool:
            assert c.alarms
            return any(SAID in body for _, body in c.alarms.since(t0))

        seen = copy.wait_for(told, limit_s, 5)
        lines = keeper_lines(c)[before:]
        r.detected = (
            f"{seen:.0f} s (three starts nobody asked for; keeper, then heartbeat)"
            if seen is not None
            else f"not within {limit_s:.0f} s"
        )
        repairs = [x for x in lines if x.startswith(("hub: term", "hub: kill", "hub: load"))]
        r.says = said_since(c, t0)
        r.note = (
            f"{len(repairs)} repair(s) by the keeper; "
            + "; ".join(x.split(" (")[0] for x in lines)[:120]
        )
        r.colour = GREEN if seen is not None and not repairs else RED
    finally:
        fault.unlink(missing_ok=True)
    took = copy.wait_for(c.up, 120, 2)
    c.note_family("hub")
    r.recovered = (
        "no, by design: it is said and left"
        if took is not None
        else "no answer 120 s after the fault"
    )


@row("hub-flaps", "hub (8700)", "the hub dies 40 s after each start")
def hub_flaps(c: copy.Copy, r: Result) -> None:
    _dies(c, r, 40, 900)


@row(
    "bad-start", "hub (8700)", "the hub dies right at each start (a bad release, a missing secret)"
)
def bad_start(c: copy.Copy, r: Result) -> None:
    _dies(c, r, 1, 900)


@row("clock-jump", "hub background loops", "the clock the hub's guard reads is a year ahead")
def clock_jump(c: copy.Copy, r: Result) -> None:
    import sqlite3

    def said() -> str:
        con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
        try:
            got = con.execute("SELECT body FROM messages WHERE body LIKE '%jumped%'").fetchall()
        finally:
            con.close()
        return str(got[0][0]) if got else ""

    (c.root / "state" / "clock").write_text(str(365 * 86400))
    try:
        seen = copy.wait_for(lambda: bool(said()), 420, 5)
        r.detected = (
            f"{seen:.0f} s (the next clean-up pass)" if seen is not None else "not within 420 s"
        )
        r.says = said()[:260] or "nothing"
        r.recovered = "by design: nothing is deleted for 24 hours, or until `hub clock-ok`"
        r.colour = GREEN if seen is not None else RED
        r.note = "only the guard's clock is faked; that nothing is deleted is shown by the tests"
    finally:
        (c.root / "state" / "clock").unlink(missing_ok=True)
        c.cli("clock-ok")


def _never_stays(
    c: copy.Copy, r: Result, name: str, called: str, after_s: int,
    argv: list[str], env: dict[str, str], well: Callable[[float], bool], limit_s: float = 1200,
    wrap: Callable[[list[str]], list[str]] = list, pid_of: Callable[[], int | None] | None = None,
) -> None:  # fmt: skip
    """A service that does not stay up: every start ends itself `after_s` seconds later, until the cause is taken away. `wrap`
    puts the command into the live job's shape (`ops run`, with its record of starts); `pid_of` then names the service itself.
    Wanted: Ayman is told once, and it comes back by itself once the cause is gone.
    The words are handed to the hub, and the copy's hub does not collect them: the heartbeat waits as in the tell rows (60 s, live
    15 minutes) and then sends them straight out. What the hub does with them (quiet hours, budget) is not seen here."""
    fault = c.root / "state" / f"die-{name}"
    c.stop_job(name, note=False)
    t = time.time()
    c.start_job(name, wrap([sys.executable, "-m", "scripts.breakit.dies", str(fault), *argv]), env)
    if copy.wait_for(lambda: well(t), 120, 2) is None:
        raise RuntimeError(f"the copy's {name} did not come up")
    rows_tell._heartbeat(c)
    time.sleep(90)  # the keeper has seen it well
    before, t0 = len(keeper_lines(c)), time.time()
    fault.write_text(str(after_s))
    try:
        c.note_family(name)
        pid = pid_of() if pid_of else c.pid(name)
        assert pid
        os.kill(pid, signal.SIGKILL)  # the next start reads the file

        def told() -> list[str]:
            assert c.alarms
            return [body for _, body in c.alarms.since(t0) if called in body]

        seen = copy.wait_for(lambda: bool(told()), limit_s, 5)
        if seen is not None:
            time.sleep(180)  # once: not again with every look
        n = len(told())
        lines = [x for x in keeper_lines(c)[before:] if x.startswith(name)]
        r.detected = (
            f"told after {seen:.0f} s" if seen is not None else f"nothing told in {limit_s:.0f} s"
        )
        r.says = said_since(c, t0)
        r.note = f"told {n} time(s); the keeper: " + (
            "; ".join(x.split(" (")[0] for x in lines)[:150] or "nothing"
        )
    finally:
        fault.unlink(missing_ok=True)
    t1 = time.time()
    back = copy.wait_for(lambda: well(t1), 180, 5)
    c.note_family(name)
    r.recovered = (
        f"{back:.0f} s after the cause was gone"
        if back is not None
        else "not within 180 s of the cause being gone"
    )
    r.colour = GREEN if seen is not None and n == 1 and back is not None else RED


def _node(c: copy.Copy, r: Result, after_s: int) -> None:
    rows_node.ensure(c)
    env = c.env(
        HUB_NODE_URL=f"http://127.0.0.1:{copy.HUB_PORT}",
        HUB_NODE_MACHINE="mini",
        HUB_NODE_TOKEN=c.tokens["node"],
        HUB_NODE_TMUX="/opt/homebrew/bin/tmux",
        HUB_NODE_HOME=str(c.root / "home"),
    )

    def well(since: float) -> bool:
        heard = rows_node._heard(c)
        return heard[0] and rows_node._age(heard[1]) < time.time() - since

    _never_stays(
        c, r, "hub-node", "The program that wakes agents", after_s, ["hub_node"], env, well
    )


def _supervisor(c: copy.Copy, r: Result, after_s: int) -> None:
    team.supervisor(c)
    beat = c.data / "run" / "beats" / "team-supervisor.json"

    def well(since: float) -> bool:
        return (
            c.pid("team-supervisor") is not None and beat.exists() and beat.stat().st_mtime > since
        )

    _never_stays(
        c, r, "team-supervisor", "The team supervisor", after_s, ["scripts.breakit.supervise"],
        team.supervisor_env(c), well,
    )  # fmt: skip


@row("node-bad-start", "hub-node", "hub-node dies right at each start")
def node_bad_start(c: copy.Copy, r: Result) -> None:
    _node(c, r, 1)


@row("node-flaps", "hub-node", "hub-node dies 40 s after each start")
def node_flaps(c: copy.Copy, r: Result) -> None:
    _node(c, r, 40)


@row("supervisor-bad-start", "team-supervisor", "the team supervisor dies right at each start")
def supervisor_bad_start(c: copy.Copy, r: Result) -> None:
    _supervisor(c, r, 1)


@row("supervisor-flaps", "team-supervisor", "the team supervisor dies 40 s after each start")
def supervisor_flaps(c: copy.Copy, r: Result) -> None:
    _supervisor(c, r, 40)


def _brain(c: copy.Copy, r: Result, name: str, called: str) -> None:
    rows_neo4j.ensure(c)  # the keeper leaves the Brain alone while its database is not there
    # brain-mcp is up for the heartbeat too, so with the real ping of the drill's Neo4j: without it its /healthz says 503
    real = {"DRILL_REAL_PING": "1"} if name == "brain-mcp" else {}
    rows_brain.ensure(
        c, name, **real
    )  # its token and secret files, and that the copy can run it at all

    def well(since: float) -> bool:
        return rows_brain.answering(c, name)

    def service() -> int:
        c.note_family(name)
        return c.family(name)[-1]

    _never_stays(
        c, r, name, called, 1, ["scripts.breakit.brainrun", rows_brain.SERVICES[name][0]], rows_brain.environment(c, **real), well,
        wrap=lambda command: copy.chain(c.repo, command, name, c.data, "practice"), pid_of=service,
    )  # fmt: skip


@row("brain-mcp-bad-start", "brain-mcp (8710)", "brain-mcp dies right at each start")
def brain_mcp_bad_start(c: copy.Copy, r: Result) -> None:
    _brain(c, r, "brain-mcp", "The Brain ")  # with the space: not "The Brain's indexer"


@row("indexer-bad-start", "brain-indexer (8711)", "the indexer dies right at each start")
def indexer_bad_start(c: copy.Copy, r: Result) -> None:
    _brain(c, r, "brain-indexer", "The Brain's indexer")
