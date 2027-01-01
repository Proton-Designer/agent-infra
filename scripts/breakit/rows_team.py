"""Faults of the team supervisor and of a team's tmux sessions, on the copy."""

from __future__ import annotations

import os
import signal
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from scripts.breakit import copy, guard, team
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, keeper_lines, row, said_since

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


def _restarted_by_keeper(c: copy.Copy, r: Result, limit_s: float) -> bool:
    """The copy's supervisor frozen: a new one, by the keeper, with the members left running."""
    team.ensure(c)
    time.sleep(30)  # its parts have left their signs
    members, old, t0, before = (
        team.windows(c),
        _supervisor_pid(c),
        time.time(),
        len(keeper_lines(c)),
    )
    family = c.family("team-supervisor")
    os.kill(family[-1] if family else old, signal.SIGSTOP)
    try:
        took = copy.wait_for(lambda: c.pid("team-supervisor") not in (None, old), limit_s, 5)
        c.note_family("team-supervisor")
        time.sleep(20 if took is not None else 0)
        lines = [x for x in keeper_lines(c)[before:] if x.startswith("team-supervisor")]
        kept = team.windows(c) == members
        r.detected = "; ".join(lines)[:220] or "not by the keeper"
        r.recovered = (
            f"{took:.0f} s"
            + (", the members ran on" if kept else ", and the members were restarted")
            if took is not None
            else f"not within {limit_s:.0f} s"
        )
        r.says = f"{_ops_lines(c, t0)}; alarm address: {said_since(c, t0)}"
        r.colour = GREEN if took is not None and kept else RED
        return took is not None
    finally:
        for pid in family:
            if copy.ledger.started_at(pid) is not None:
                os.kill(pid, signal.SIGCONT)


@row("supervisor-hang", "team-supervisor", "the team supervisor frozen (SIGSTOP)")
def supervisor_hang(c: copy.Copy, r: Result) -> None:
    _restarted_by_keeper(c, r, 720)


@row(
    "planted-no-beats",
    "planted check",
    "the same supervisor leaving no sign of life: this row must turn red",
)
def planted_no_beats(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    c.stop_job("team-supervisor")
    (c.data / "run" / "beats" / "team-supervisor.json").unlink(missing_ok=True)
    team.start_supervisor(c, DRILL_NO_BEATS="1")
    try:
        _restarted_by_keeper(c, r, 600)
    finally:
        c.stop_job("team-supervisor")
        team.start_supervisor(c)


@row(
    "supervisor-main-stuck",
    "team-supervisor",
    "the supervisor's main loop stuck in a call that never returns; its reports go on",
)
def supervisor_main_stuck(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    members, old, t0, before = (
        team.windows(c),
        _supervisor_pid(c),
        time.time(),
        len(keeper_lines(c)),
    )
    (c.root / "state" / "main-stuck").write_text("")
    try:
        took = copy.wait_for(lambda: c.pid("team-supervisor") not in (None, old), 1320, 10)
        c.note_family("team-supervisor")
        time.sleep(20 if took is not None else 0)
        lines = [x for x in keeper_lines(c)[before:] if x.startswith("team-supervisor")]
        kept = team.windows(c) == members
        r.detected = "; ".join(lines)[:220] or "not by the keeper"
        r.recovered = (
            f"{took:.0f} s"
            + (", the members ran on" if kept else ", and the members were restarted")
            if took is not None
            else "not within 1320 s"
        )
        r.says = said_since(c, t0)
        r.colour = GREEN if took is not None and kept and any("`main`" in x for x in lines) else RED
    finally:
        (c.root / "state" / "main-stuck").unlink(missing_ok=True)


@row(
    "two-supervisors",
    "team-supervisor",
    "a second supervisor started by hand on the same state folder",
)
def two_supervisors(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    members, first = team.windows(c), _supervisor_pid(c)
    try:
        done = subprocess.run(
            [sys.executable, "-m", "scripts.breakit.supervise"],
            cwd=c.root, env=team.supervisor_env(c), capture_output=True, text=True, timeout=30, check=False,
        )  # fmt: skip
        code, said = done.returncode, done.stderr.strip()[-160:]
    except subprocess.TimeoutExpired:
        code, said = None, "it went on running beside the first"
    r.detected = "at its start: the lock on the state folder"
    r.recovered = f"the second ended with {code}" if code is not None else "not ended"
    r.says = said
    kept = team.windows(c) == members and _supervisor_pid(c) == first
    r.colour = GREEN if code == 1 and kept else RED


@row("registry-damaged", "team-supervisor", "the team's record on the host overwritten with junk")
def registry_damaged(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    record = c.root / "state" / "teams" / "teams" / f"{team.TEAM}.json"
    whole = record.read_text()
    members, t0 = team.windows(c), time.time()
    try:
        record.write_text("{junk")
        name, pid = next(iter(members.items()))
        c.ledger.process(pid, "member")
        os.kill(pid, signal.SIGKILL)
        took = copy.wait_for(lambda: team.windows(c).get(name) not in (None, pid), 240, 3)
        told = copy.wait_for(lambda: _told(c, t0, "cannot be read"), 90, 3)
        r.detected = "by the supervisor's next pass" if told is not None else "nobody is told"
        r.recovered = (
            f"the member is back after {took:.0f} s"
            if took is not None
            else "the member stays away"
        )
        r.says = "the team's lead is told" if told is not None else "nothing"
        r.colour = GREEN if took is not None and told is not None else RED
    finally:
        record.write_text(whole)


def _told(c: copy.Copy, after: float, word: str) -> bool:
    since = datetime.fromtimestamp(after, UTC).isoformat()[:19]
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        got = con.execute("SELECT body FROM messages WHERE created_at >= ?", (since,)).fetchall()
    finally:
        con.close()
    return any(word in str(body) for (body,) in got)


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


def _panes(c: copy.Copy, name: str) -> list[int]:
    """The live processes in every window of that name: two of them would be a member started twice."""
    out = team.tmux(c, "list-panes", "-a", "-F", "#{window_name} #{pane_pid} #{pane_dead}").stdout
    rows = (line.split() for line in out.splitlines())
    return [int(pid) for n, pid, dead in rows if n == name and dead == "0"]


@row(
    "member-dead-hub-away",
    "tmux sessions",
    "the hub is stopped, then one team member's process killed (kill -9)",
)
def member_dead_hub_away(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    name, pid = sorted(team.windows(c).items())[0]
    c.stop_job("hub")
    time.sleep(30)  # the supervisor has met the silent hub before the member dies
    t0 = time.time()
    os.kill(pid, signal.SIGKILL)
    took = copy.wait_for(lambda: team.windows(c).get(name) not in (None, pid), 90, 2)
    again = team.windows(c).get(name)
    c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"))
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError("the copy's hub did not come back")
    time.sleep(45)  # with the hub back, a second start of the same member would show now
    now = _panes(c, name)
    r.detected = (
        "by the supervisor's next look" if took is not None else "not while the hub was away"
    )
    r.recovered = (
        f"{took:.0f} s, with the hub away"
        if took is not None
        else "not within 90 s with the hub away"
    )
    r.says = said_since(c, t0)
    r.note = f"with the hub back: {len(now)} process(es) in the member's window"
    r.colour = GREEN if took is not None and now == [again] else RED


@row(
    "tmux-socket-gone",
    "tmux sessions",
    "the socket file of the team's tmux server removed while the server runs",
)
def tmux_socket_gone(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    time.sleep(45)  # a look of the supervisor writes down which server answers
    before, server = team.windows(c), team.server_pid(c)
    sock = Path(guard.inside(team.socket_of(c.root), c.root))  # never the socket of the live server
    t0 = time.time()
    sock.unlink()
    took = copy.wait_for(sock.exists, 180, 2)
    time.sleep(45)  # a member taken for dead would have been started again by now
    kept = took is not None and team.server_pid(c) == server and team.windows(c) == before
    r.detected = "by the supervisor's next look" if took is not None else "not within 180 s"
    r.recovered = (
        f"{took:.0f} s, the same server and members"
        if kept
        else "not: "
        + ("the socket is still gone" if took is None else "the members are not the ones of before")
    )
    r.says = said_since(c, t0)
    r.colour = GREEN if kept else RED


@row(
    "sign-in-expired",
    "Claude sign-ins",
    "a member's window shows Claude's own 'Login expired' line",
)
def sign_in_expired(c: copy.Copy, r: Result) -> None:
    team.ensure(c)
    screen = next(iter(sorted((c.root / "bin").glob(f"screen-{team.TEAM}-engineer*"))))
    t0 = time.time()
    with screen.open("a") as f:
        f.write("\u23bf Login expired \u00b7 Please run /login\n\n\u276f \n")
    told = copy.wait_for(lambda: "login" in _messages(c, t0).lower(), 360, 5)
    r.detected = (
        f"{told:.0f} s (supervisor: a message to the lead)"
        if told is not None
        else "not within 360 s"
    )
    r.says = _messages(c, t0)[:200] or "nothing"
    r.recovered = "no: signing in is a person's job"
    r.colour = RED
    r.note = "a sign-in at another company: one of the three cases the brief lets wait for Ayman"


def _messages(c: copy.Copy, after: float) -> str:
    """What the copy's hub got since `after`, but for the drill's own writes."""
    import sqlite3
    from datetime import UTC, datetime

    since = datetime.fromtimestamp(after, UTC).isoformat()[:19]
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        got = con.execute(
            "SELECT sender_id, body FROM messages WHERE created_at >= ?", (since,)
        ).fetchall()
    finally:
        con.close()
    return "; ".join(f"{who}: {str(body)[:150]}" for who, body in got)


@row(
    "supervisor-dies-starting-a-team",
    "team-supervisor",
    "kill -9 of the supervisor while it is starting a new team",
)
def dies_mid_start(c: copy.Copy, r: Result) -> None:
    import sqlite3

    team.supervisor(c)
    team_id, t0 = "drillteam2", time.time()
    team.create(c, team_id, "Drill team two")
    if (
        copy.wait_for(lambda: ("launch", "running") in team.run_states(c, team_id), 120, 0.2)
        is None
    ):
        raise RuntimeError(
            f"the start was not caught in the middle: {team.run_states(c, team_id)[-3:]}"
        )
    os.kill(_supervisor_pid(c), signal.SIGKILL)
    time.sleep(30)
    carried_on = ("_run", "succeeded") in team.run_states(c, team_id)
    # made-up clock: the run's rows are made 31 minutes old, which is when the hub's own sweep gives up on a silent engine
    con = sqlite3.connect(c.db, timeout=30)
    with con:
        con.execute(
            "UPDATE provision_runs SET at=strftime('%Y-%m-%dT%H:%M:%fZ', at, '-31 minutes') WHERE team_id=?",
            (team_id,),
        )
    con.close()
    seen = copy.wait_for(lambda: ("_run", "failed") in team.run_states(c, team_id), 180, 3)
    time.sleep(20)
    r.detected = (
        "after 30 minutes, by the hub: 'engine went silent' (made-up clock)"
        if seen is not None
        else "not even after 31 minutes"
    )
    r.recovered = (
        "yes, the new supervisor finished it"
        if carried_on or ("_run", "succeeded") in team.run_states(c, team_id)
        else "no: the run is marked failed and nobody starts it again"
    )
    r.says = _messages(c, t0)[:200] or "no message to anybody"
    r.colour = GREEN if carried_on else RED
    if pid := team.server_pid(c):
        c.ledger.process(pid, "tmux server")
