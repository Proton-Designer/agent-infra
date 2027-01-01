"""Faults of the team supervisor and of a team's tmux sessions, on the copy."""

from __future__ import annotations

import os
import signal
import time

from scripts.breakit import copy, team
from scripts.breakit.rows import GREEN, RED, Result, row, said_since

HANG_LIMIT_S = 480.0


def _supervisor_pid(c: copy.Copy) -> int:
    pid = c.pid("team-supervisor")
    if pid is None:
        raise RuntimeError("the copy's supervisor is not running")
    return pid


def _ops_lines(c: copy.Copy, after: float) -> str:
    """What the copy's hub wrote to its #ops room, which is where a silent machine is told."""
    import sqlite3
    from datetime import UTC, datetime

    since = datetime.fromtimestamp(after, UTC).isoformat()[:19]
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        got = con.execute(
            "SELECT body FROM messages WHERE room_id='room-ops' AND created_at >= ?", (since,)
        ).fetchall()
    finally:
        con.close()
    return "; ".join(str(body)[:90] for (body,) in got) or "nothing in #ops"


@row("supervisor-crash", "team-supervisor", "kill -9 of the team supervisor")
def supervisor_crash(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    members, old, t0 = team.windows(c), _supervisor_pid(c), time.time()
    os.kill(old, signal.SIGKILL)
    took = copy.wait_for(lambda: c.pid("team-supervisor") not in (None, old), 90)
    c.note_family("team-supervisor")
    time.sleep(20)  # long enough for a new one to restart members it wrongly takes for gone
    kept = team.windows(c) == members
    r.detected = "at once (launchd sees the exit)"
    r.recovered = (
        f"{took:.0f} s" + (", the members ran on" if kept else ", and the members were restarted")
        if took is not None
        else "not within 90 s"
    )
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


@row("supervisor-hang", "team-supervisor", "the team supervisor frozen (SIGSTOP)")
def supervisor_hang(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    old, t0 = _supervisor_pid(c), time.time()
    os.kill(old, signal.SIGSTOP)
    try:
        seen = copy.wait_for(lambda: "nothing in #ops" != _ops_lines(c, t0), HANG_LIMIT_S, 5)
        r.detected = (
            f"{seen:.0f} s (the hub: machine silent)"
            if seen is not None
            else f"not within {HANG_LIMIT_S:.0f} s"
        )
        r.recovered = (
            "no: nothing restarts a frozen supervisor" if c.pid("team-supervisor") == old else "yes"
        )
        r.says = f"{_ops_lines(c, t0)}; alarm address: {said_since(c, t0)}"
        r.colour = RED if c.pid("team-supervisor") == old else GREEN
    finally:
        if copy.ledger.started_at(old) is not None:
            os.kill(old, signal.SIGCONT)


@row(
    "tmux-server-dead", "tmux sessions", "the team's tmux server killed (every member gone at once)"
)
def tmux_dead(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    old, t0 = team.server_pid(c), time.time()
    team.tmux(c, "kill-server")
    took = copy.wait_for(lambda: len(team.windows(c)) >= 2 and team.server_pid(c) != old, 420, 2)
    if pid := team.server_pid(c):
        c.ledger.process(pid, "tmux server")
    r.detected = "by the supervisor's next look"
    r.recovered = f"{took:.0f} s, both members back" if took is not None else "not within 420 s"
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


@row("member-dead", "tmux sessions", "one team member's process killed (kill -9)")
def member_dead(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    name, pid = sorted(team.windows(c).items())[0]
    t0 = time.time()
    os.kill(pid, signal.SIGKILL)
    took = copy.wait_for(lambda: team.windows(c).get(name) not in (None, pid), 420, 2)
    r.detected = "by the supervisor's next look"
    r.recovered = f"{took:.0f} s" if took is not None else "not within 420 s"
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED
