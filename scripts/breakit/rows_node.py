"""Faults of hub-node (the program that rings agents on a machine) and of its line to the hub, on the copy."""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
import time
import urllib.request
from datetime import UTC, datetime

from hub_node.actions import TMUX_TEXT
from scripts.breakit import copy, guard, team
from scripts.breakit.rows import GREEN, RED, Result, hub_argv, keeper_lines, row, said_since

NODE = "node-mini"


def _heard(c: copy.Copy) -> tuple[bool, str]:
    """(connected, heartbeat time) as the copy's hub has them."""
    con = sqlite3.connect(f"file:{c.db}?mode=ro", uri=True, timeout=10)
    try:
        got = con.execute(
            "SELECT connected, heartbeat_at FROM presence WHERE agent_id=?", (NODE,)
        ).fetchone()
    finally:
        con.close()
    return (bool(got[0]), str(got[1])) if got else (False, "")


def _age(at: str) -> float:
    from datetime import UTC, datetime

    return (datetime.now(UTC) - datetime.fromisoformat(at)).total_seconds() if at else float("inf")


def ensure(c: copy.Copy) -> None:
    if "node" not in c.tokens:
        c.make_token(
            "node",
            "agent",
            "create",
            NODE,
            "--kind",
            "sdk_worker",
            "--machine",
            "mini",
            "--scopes",
            "hub:read",
        )
    if not c.loaded("hub-node"):
        env = c.env(
            HUB_NODE_URL=f"http://127.0.0.1:{copy.HUB_PORT}",
            HUB_NODE_MACHINE="mini",
            HUB_NODE_TOKEN=c.tokens["node"],
            HUB_NODE_TMUX="/opt/homebrew/bin/tmux",
            HUB_NODE_HOME=str(c.root / "home"),
        )
        c.start_job("hub-node", [sys.executable, "-m", "hub_node"], env)
    if copy.wait_for(lambda: _heard(c)[0], 60) is None:
        raise RuntimeError("the copy's hub-node did not connect")
    c.note_family("hub-node")


@row("node-crash", "hub-node", "kill -9 of hub-node")
def node_crash(c: copy.Copy, r: Result) -> None:
    ensure(c)
    old, t0 = c.pid("hub-node"), time.time()
    assert old
    os.kill(old, signal.SIGKILL)
    took = copy.wait_for(
        lambda: (
            c.pid("hub-node") not in (None, old)
            and _heard(c)[0]
            and _age(_heard(c)[1]) < time.time() - t0
        ),
        120,
    )
    c.note_family("hub-node")
    r.detected = "at once (launchd sees the exit)"
    r.recovered = f"connected again after {took:.0f} s" if took is not None else "not within 120 s"
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


@row("node-hang", "hub-node", "hub-node frozen (SIGSTOP)")
def node_hang(c: copy.Copy, r: Result) -> None:
    ensure(c)
    time.sleep(20)
    old, t0, before = c.pid("hub-node"), time.time(), len(keeper_lines(c))
    assert old
    os.kill(old, signal.SIGSTOP)
    try:
        took = copy.wait_for(
            lambda: (
                c.pid("hub-node") not in (None, old)
                and _heard(c)[0]
                and _age(_heard(c)[1]) < time.time() - t0
            ),
            720,
            5,
        )
        c.note_family("hub-node")
        lines = [x for x in keeper_lines(c)[before:] if x.startswith("hub-node")]
        r.detected = "; ".join(lines)[:220] or "not by the keeper"
        r.recovered = (
            f"connected again after {took:.0f} s" if took is not None else "not within 720 s"
        )
        r.says = said_since(c, t0)
        r.colour = GREEN if took is not None else RED
    finally:
        if copy.ledger.started_at(old) is not None:
            os.kill(old, signal.SIGCONT)


@row(
    "node-hub-back",
    "wakes / doorbells",
    "the hub gone for 2 minutes under a connected hub-node, then started again",
)
def node_hub_back(c: copy.Copy, r: Result) -> None:
    ensure(c)
    old, t0 = c.pid("hub-node"), time.time()
    c.stop_job("hub")
    time.sleep(120)
    c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"))
    back = time.time()
    copy.wait_for(c.up, 60)
    took = copy.wait_for(lambda: _heard(c)[0] and _age(_heard(c)[1]) < time.time() - back, 120)
    c.note_family("hub")
    r.detected = "hub-node sees its line drop"
    r.recovered = (
        f"connected again {time.time() - back:.0f} s after the hub's start"
        if took is not None
        else "not within 120 s"
    )
    r.says = said_since(c, t0) + ("" if c.pid("hub-node") == old else "; hub-node was restarted")
    r.colour = GREEN if took is not None else RED


# ------------------------------------------------------------------------------------- phase 10: where rings go, and when

STALE = "00000000-0000-4000-8000-00000000dead"  # shaped like a session id, and no session has it: no record


def _dm(c: copy.Copy, token: str, to: str, text: str) -> None:
    url = guard.url(f"http://127.0.0.1:{copy.HUB_PORT}/v1/dm/{to}/messages")
    req = urllib.request.Request(url, data=json.dumps({"body": text}).encode(), headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})  # fmt: skip  # noqa: S310
    with urllib.request.urlopen(req, timeout=20) as got:  # noqa: S310
        got.read()


def _sql(c: copy.Copy, sql: str, *args: object) -> list[tuple]:
    con = sqlite3.connect(c.db, timeout=30)  # the copy's own database
    try:
        with con:
            return con.execute(sql, args).fetchall()
    finally:
        con.close()


def _wake_of(session: str) -> str:
    return json.dumps({"type": "tmux", "target": {"session_id": session}})


def _restart_hub(c: copy.Copy, **settings: str) -> None:
    c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"), **settings)
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError("the copy's hub did not come back")


@row("wake-target-stale", "doorbell", "a member's ring points at a session that is gone")
def wake_target_stale(c: copy.Copy, r: Result) -> None:
    c.stop_job("hub")
    _restart_hub(c, HUB_WAKE_REPAIR="on")
    ensure(c)
    team.ensure(c)
    ((member,),) = _sql(
        c, "SELECT id FROM agents WHERE id LIKE ? AND revoked_at IS NULL", f"{team.TEAM}-engineer%"
    )
    _sql(c, "UPDATE agents SET wake=?, machine='mini' WHERE id=?", _wake_of(STALE), member)
    # a target goes stale long after it was registered; the supervisor tries a member's registration once in HEAL_EVERY_S
    # (10 min) and may just have done so while the team came up, so it starts anew
    c.stop_job("team-supervisor")
    team.supervisor(c)
    failed = "SELECT COUNT(*) FROM wake_log WHERE agent_id=? AND error='unknown_session'"
    t0, sent = time.time(), 0.0

    def dropped() -> bool:
        nonlocal sent
        if time.time() - sent > 75 and _sql(c, failed, member)[0][0] < 2:
            sent = time.time()
            _dm(c, c.tokens["owner"], member, "drill: are you there")
        ((wake,),) = _sql(c, "SELECT wake FROM agents WHERE id=?", member)
        return STALE not in (wake or "")

    took = copy.wait_for(dropped, 300, 3)
    r.detected = (
        f"{took:.0f} s: {_sql(c, failed, member)[0][0]} rings answered unknown_session, the target taken away"
        if took is not None
        else f"not within 300 s ({_sql(c, failed, member)[0][0]} unknown_session)"
    )
    anew = copy.wait_for(
        lambda: _sql(c, "SELECT wake FROM agents WHERE id=?", member)[0][0] is not None, 180, 3
    )
    r.recovered = (
        f"the supervisor registered the present session {anew:.0f} s later"
        if took is not None and anew is not None
        else "no new target within 180 s: the member cannot be rung"
    )
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None and anew is not None else RED


def _after_stop(c: copy.Copy, r: Result, tag: str, away_s: float) -> None:
    """Six agents with unread mail and no ring yet, and a hub that says it was last at work `away_s` ago."""
    ensure(c)
    ringer = f"ringer-{tag}"
    c.make_token(
        ringer,
        "agent",
        "create",
        f"drill-{ringer}",
        "--kind",
        "sdk_worker",
        "--scopes",
        "hub:read,hub:send",
    )
    names = [f"drill-{tag}-{i}" for i in range(6)]
    for name in names:
        c.make_token(
            name,
            "agent",
            "create",
            name,
            "--kind",
            "sdk_worker",
            "--machine",
            "mini",
            "--scopes",
            "hub:read",
        )
        _dm(c, c.tokens[ringer], name, "drill: owed after the stop")
    c.stop_job("hub")
    for i, name in enumerate(names):
        _sql(
            c,
            "UPDATE agents SET wake=? WHERE id=?",
            _wake_of(f"00000000-0000-0000-0000-0000000000{i:02d}"),
            name,
        )
    _sql(
        c,
        "INSERT INTO hub_state(key, value, updated_at) VALUES ('alive_probe', ?, '') ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        datetime.fromtimestamp(time.time() - away_s, UTC).isoformat(),
    )
    t0 = time.time()
    _restart_hub(c)
    marks = ",".join("?" * len(names))
    rings = f"SELECT MIN(at) FROM wake_log WHERE agent_id IN ({marks}) AND type='tmux' GROUP BY agent_id"
    copy.wait_for(lambda: len(_sql(c, rings, *names)) == len(names), 420, 3)
    at = sorted(
        datetime.fromisoformat(x.replace("Z", "+00:00")).timestamp()
        for (x,) in _sql(c, rings, *names)
    )
    at_once = sum(x - at[0] < 5 for x in at) if at else 0
    gaps = [round(b - a) for a, b in zip(at[2:], at[3:], strict=False)]
    r.detected = f"{len(at)} of {len(names)} rung, {at_once} of them within 5 s"
    r.recovered = (
        f"the rest {gaps} s apart, the last {at[-1] - at[0]:.0f} s after the first"
        if at
        else "none rung"
    )
    r.says = said_since(c, t0)
    lined = len(at) == len(names) and at_once <= 3 and all(g >= 15 for g in gaps)
    r.colour = GREEN if lined else RED


@row("storm-after-stop", "doorbell", "the hub starts after an hour away with six rings owed")
def storm_after_stop(c: copy.Copy, r: Result) -> None:
    _after_stop(c, r, "storm", 3600)


@row(
    "planted-storm",
    "planted check",
    "the same six rings after a stop nobody would call long: this row must turn red",
)
def planted_storm(c: copy.Copy, r: Result) -> None:
    _after_stop(c, r, "planted", 0)


OWN = "drillown"


@row(
    "own-tmux-server",
    "tmux sessions",
    "a ring into a team with a tmux server of its own, then that server killed",
)
def own_tmux_server(c: copy.Copy, r: Result) -> None:
    ensure(c)
    team.ensure(c)
    (c.root / "home" / ".claude").mkdir(
        exist_ok=True
    )  # the stand-ins name it as their config folder
    switch = c.root / "state" / "teams" / "own-tmux.on"
    switch.touch()
    label = f"team-{OWN}"
    sock = team.socket_of(c.root).parent / label

    def own_windows() -> dict[str, str]:
        out = team.on_own_server(
            c, sock, "list-panes", "-a", "-F", "#{window_name} #{pane_pid}"
        ).stdout
        return dict(line.split() for line in out.splitlines())

    try:
        if not team.run_states(c, OWN):
            team.create(c, OWN, "Own team")

        def made() -> bool:
            return ("_run", "succeeded") in team.run_states(c, OWN) and len(own_windows()) >= 2

        if copy.wait_for(lambda: sock.exists() and made(), 360, 3) is None:
            r.detected = "the team never came up in a server of its own"
            r.recovered, r.says, r.colour = "not tried", "nothing", RED
            return
        apart = team.tmux(c, "has-session", "-t", f"={label}").returncode != 0
        others = team.windows(c)
        ((member,),) = _sql(
            c, "SELECT id FROM agents WHERE id LIKE ? AND revoked_at IS NULL", f"{OWN}-engineer%"
        )
        registered = "SELECT COUNT(*) FROM agents WHERE id=? AND wake IS NOT NULL"
        copy.wait_for(lambda: _sql(c, registered, member)[0][0], 180, 3)

        def lines() -> dict[tuple[str, str], int]:
            """How often each window of both teams shows the ring line, as {(session, window): count}."""
            shot = ("capture-pane", "-p", "-J", "-S", "-200", "-t")
            got = {}
            for w in own_windows():
                text = team.on_own_server(c, sock, *shot, f"={label}:={w}").stdout
                got[label, w] = text.count(TMUX_TEXT[:25])
            for w in others:
                text = team.tmux(c, *shot, f"=team-{team.TEAM}:={w}").stdout
                got[f"team-{team.TEAM}", w] = text.count(TMUX_TEXT[:25])
            return got

        before_lines = lines()  # what was typed before this row looked is not this row's
        since = _sql(c, "SELECT strftime('%Y-%m-%dT%H:%M:%fZ', 'now')")[0][0]
        t0, sent = time.time(), 0.0

        def rung() -> bool:
            nonlocal sent
            if time.time() - sent > 75:
                sent = time.time()
                _dm(c, c.tokens["owner"], member, "drill: are you there")
            ok = "SELECT COUNT(*) FROM wake_log WHERE agent_id=? AND type='tmux' AND ok=1"
            return _sql(c, ok, member)[0][0] > 0

        took = copy.wait_for(rung, 240, 3)
        after_lines = lines()
        grew = [at for at, n in after_lines.items() if n > before_lines.get(at, 0)]
        of = dict(
            _sql(
                c,
                "SELECT tmux_target, agent_id FROM team_members WHERE team_id IN (?, ?)",
                OWN,
                team.TEAM,
            )
        )
        rang = "SELECT COUNT(*) FROM wake_log WHERE agent_id=? AND type='tmux' AND ok=1 AND at>=?"
        # a new line in a window whose member the hub rang nobody for would be a ring in the wrong server
        stray = [
            f"{s}:{w}" for s, w in grew if not _sql(c, rang, of.get(f"{s}:{w}", ""), since)[0][0]
        ]
        reached = any(s == label and of.get(f"{s}:{w}") == member for s, w in grew)
        before = own_windows()
        t1 = time.time()
        team.on_own_server(c, sock, "kill-server")

        def back() -> bool:
            now = own_windows() if sock.exists() else {}
            return len(now) >= 2 and not set(now.values()) & set(before.values())

        again = copy.wait_for(back, 240, 3)
        untouched = team.windows(c) == others
        r.detected = (
            f"ring typed {took:.0f} s after the message; in the member's own window: {reached}"
            if took is not None
            else "no ring reached the member within 240 s"
        )
        r.recovered = (
            f"its members back {time.time() - t1:.0f} s after the server was killed"
            if again is not None
            else "its members did not come back within 240 s"
        )
        r.note = (
            f"apart from the default server: {apart}; new lines where nobody was rung: {stray or 'nowhere'}; "
            f"other team untouched: {untouched}"
        )
        r.says = said_since(c, t0)
        good = (
            apart and took is not None and reached and not stray and again is not None and untouched
        )
        r.colour = GREEN if good else RED
    finally:
        switch.unlink(missing_ok=True)
        c.stop_job("team-supervisor")  # else it starts the team's server again
        team.end_own_servers(c)
