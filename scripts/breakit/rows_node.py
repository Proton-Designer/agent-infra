"""Faults of hub-node (the program that rings agents on a machine) and of its line to the hub, on the copy."""

from __future__ import annotations

import os
import signal
import sqlite3
import sys
import time

from scripts.breakit import copy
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
