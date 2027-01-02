"""The faults, one function each. Every one breaks the copy for real, then only watches: what noticed, what brought it back on
its own, what was said. A row is green when the copy came back by itself, red when it did not, empty when it was not run."""

from __future__ import annotations

import json
import os
import shutil
import signal
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass

from scripts.breakit import copy

GREEN, RED, EMPTY = "green", "red", "empty"


def expected(key: str) -> str:
    """The colour a row ends in when all is well: a planted one must be red."""
    return RED if key.startswith("planted") else GREEN


@dataclass
class Result:
    key: str
    mechanic: str  # the row of audits/20-28-dependency-map.md it belongs to
    broken: str
    detected: str = ""
    recovered: str = ""
    says: str = ""
    colour: str = EMPTY
    note: str = ""
    run: str = ""

    def dict(self) -> dict[str, str]:
        return asdict(self)


ROWS: dict[str, tuple[str, str, Callable[[copy.Copy, Result], None]]] = {}


def row(key: str, mechanic: str, broken: str):
    def add(fn):
        ROWS[key] = (mechanic, broken, fn)
        return fn

    return add


def said_since(c: copy.Copy, at: float) -> str:
    assert c.alarms
    got = c.alarms.since(at)
    return "; ".join(f"after {t - at:.0f} s: {body}" for t, body in got) or "nothing"


def keeper_lines(c: copy.Copy) -> list[str]:
    """What the keeper did or would have done: "hub: term (it has not answered for 3 looks)"."""
    try:
        lines = (c.data / "run" / "incidents.jsonl").read_text().splitlines()
    except OSError:
        return []
    got = [json.loads(x) for x in lines if '"by": "keeper"' in x]
    return [f"{x['key'].split(':')[0]}: {x['did']} ({x['what']})" for x in got]


def settle(c: copy.Copy) -> None:
    """Every row starts from a hub at work with fresh keeper and heartbeat counts."""
    (c.root / "state" / "fault").unlink(missing_ok=True)
    if not c.loaded("hub"):
        c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"))
    if copy.wait_for(c.ready, 240, 2) is None:
        raise RuntimeError(f"the copy's hub is not ready before a fault: {c.answer()[1]}")
    # with a time in it, so that the next run judges at once; empty limits, or one row's restarts would count against the next
    (c.data / "run").mkdir(exist_ok=True)
    (c.data / "run" / "keeper.json").write_text(json.dumps({"at": time.time(), "services": {}}))
    # the starts of rows before this one: three would read as a service that flaps, and the keeper would leave it alone
    for f in (c.data / "run").glob("*.starts"):
        f.unlink()
    for f in (c.data / "run" / "say").glob("keeper*.txt"):
        f.unlink()
    shutil.rmtree(c.data / "heartbeat", ignore_errors=True)
    c.note_family("hub")
    assert c.alarms
    c.alarms.refusing = False
    c.alarms.got.clear()


def hub_argv(c: copy.Copy) -> list[str]:
    return c.hub_command("scripts.breakit.faulty_hub")


def service_pid(c: copy.Copy) -> int:
    family = c.family("hub")
    if len(family) < 3:
        raise RuntimeError("the copy's hub has no process under its wrapper")
    return family[-1]


def came_back(c: copy.Copy, r: Result, t0: float, old: int, limit_s: float) -> bool:
    """Wait for a NEW service process that answers /healthz, with the old one gone (else the answer may be the old one's);
    fills `recovered`."""

    def again() -> bool:
        family = c.family("hub")
        return (
            len(family) >= 3
            and family[-1] != old
            and copy.ledger.started_at(old) is None
            and c.up()
        )

    took = copy.wait_for(again, limit_s)
    c.note_family("hub")
    r.recovered = f"{time.time() - t0:.0f} s" if took is not None else f"not within {limit_s:.0f} s"
    return took is not None


# --------------------------------------------------------------------------------------------------------------- the hub


@row("hub-crash", "hub (8700)", "kill -9 of the hub process")
def hub_crash(c: copy.Copy, r: Result) -> None:
    old, t0 = service_pid(c), time.time()
    os.kill(old, signal.SIGKILL)
    back = came_back(c, r, t0, old, 90)
    r.detected = "at once (launchd sees the exit)"
    r.says = said_since(c, t0)
    r.colour = GREEN if back else RED


@row(
    "hub-job-pid-crash",
    "hub (8700)",
    "kill -9 of the process launchd started for the job (live: the supervisor's guard)",
)
def hub_job_pid_crash(c: copy.Copy, r: Result) -> None:
    old, top, t0 = service_pid(c), c.pid("hub"), time.time()
    assert top
    os.kill(top, signal.SIGKILL)
    back = came_back(c, r, t0, old, 90)
    r.detected = (
        "ops/supervise.py sees its parent go and ends the hub; launchd starts the job again"
    )
    r.says = said_since(c, t0)
    r.colour = GREEN if back else RED


def _hang(c: copy.Copy, r: Result, limit_s: float) -> None:
    old, t0, before = service_pid(c), time.time(), len(keeper_lines(c))
    os.kill(old, signal.SIGSTOP)
    try:
        seen = copy.wait_for(
            lambda: any(x.startswith("hub: term") for x in keeper_lines(c)[before:]), limit_s, 1
        )
        r.detected = (
            f"{seen:.0f} s (keeper: 3 looks, one a minute)"
            if seen is not None
            else f"not by the keeper within {limit_s:.0f} s"
        )
        back = came_back(c, r, t0, old, 120 if seen is not None else 1)
        r.says = said_since(c, t0)
        r.note = "; ".join(x.split(" (")[0] for x in keeper_lines(c)[before:])[:200]
        r.colour = GREEN if back else RED
    finally:
        if copy.ledger.started_at(old) is not None:
            os.kill(old, signal.SIGCONT)


@row("hub-hang", "hub (8700)", "the hub process frozen (SIGSTOP): alive, answers nothing")
def hub_hang(c: copy.Copy, r: Result) -> None:
    _hang(c, r, 420)


@row(
    "planted-keeper-practice",
    "planted check",
    "the same frozen hub with the keeper in practice: this row must turn red",
)
def planted(c: copy.Copy, r: Result) -> None:
    c.stop_job("keeper")
    c.start_keeper(on="")
    try:
        old, t0, before = service_pid(c), time.time(), len(keeper_lines(c))
        os.kill(old, signal.SIGSTOP)
        try:
            seen = copy.wait_for(
                lambda: any(x.startswith("hub: would") for x in keeper_lines(c)[before:]), 420, 1
            )
            r.detected = (
                f"{seen:.0f} s (practice only writes it down)"
                if seen is not None
                else "not within 420 s"
            )
            back = came_back(c, r, t0, old, 90)
            r.says = said_since(c, t0)
            r.colour = GREEN if back else RED
        finally:
            if copy.ledger.started_at(old) is not None:
                os.kill(old, signal.SIGCONT)
    finally:
        c.stop_job("keeper")
        c.start_keeper()


def _loop_fault(
    c: copy.Copy, r: Result, kind: str, loop: str, detect_limit_s: float, back_limit_s: float
) -> None:
    t0 = time.time()
    (c.root / "state" / "fault").write_text(f"{kind} {loop}")
    old = service_pid(c)
    late: dict = {}

    def noticed() -> bool:
        body = c.answer()[1]
        for part in body.get("late", []):
            if part.get("part") == loop:
                late.update(part)
        return bool(late)

    seen = copy.wait_for(noticed, detect_limit_s, 2)
    if seen is None:
        r.detected, r.colour = f"/readyz did not name it within {detect_limit_s:.0f} s", RED
        r.says = said_since(c, t0)
        return
    r.detected = f"{seen:.0f} s (/readyz: {'ended' if late['ended'] else 'silent'})"
    took = copy.wait_for(
        lambda: len(family := c.family("hub")) >= 3 and family[-1] != old and c.ready(),
        back_limit_s,
        2,
    )
    c.note_family("hub")
    r.recovered = (
        f"{time.time() - t0:.0f} s" if took is not None else f"not within {time.time() - t0:.0f} s"
    )
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


@row(
    "loop-ends",
    "hub background loops",
    "one background loop (loop breaks) ends with an error",
)
def loop_ends(c: copy.Copy, r: Result) -> None:
    _loop_fault(c, r, "end", "loop breaks", 30, 480)  # a loop no setting switches off


@row(
    "loop-stalls",
    "hub background loops",
    "one background loop (rules) stops passing: no error, no end",
)
def loop_stalls(c: copy.Copy, r: Result) -> None:
    _loop_fault(c, r, "stall", "rules", 660, 600)  # late, then the keeper's five looks


# ------------------------------------------------------------------------------------------------------------- database


@row("db-locked", "database file", "another program holds the database's write lock for 7 minutes")
def db_locked(c: copy.Copy, r: Result) -> None:
    hub, t0 = service_pid(c), time.time()
    held = sqlite3.connect(c.db, timeout=30, isolation_level=None)
    try:
        held.execute("BEGIN IMMEDIATE")
        seen = copy.wait_for(
            lambda: any(p.get("part") == "database writes" for p in c.answer()[1].get("late", [])),
            420,
            5,
        )
        r.detected = (
            f"{seen:.0f} s (/readyz: database writes)" if seen is not None else "not within 420 s"
        )
        time.sleep(max(0, 600 - (time.time() - t0)))  # the keeper says it, the heartbeat sends it
        r.says = said_since(c, t0)
        left_alone = service_pid(c) == hub
    finally:
        held.close()
    took = copy.wait_for(c.ready, 180, 2)
    r.recovered = (
        f"{took:.0f} s after the lock was let go"
        if took is not None
        else "not within 180 s of the release"
    )
    told = "Another program holds" in r.says
    r.colour = GREEN if took is not None and seen is not None and left_alone and told else RED
    r.note = (
        f"the hub was {'left running' if left_alone else 'RESTARTED'}; the holder was {'named' if told else 'NOT named'}; "
        "nothing ends the program that holds the lock"
    )


@row(
    "db-damaged",
    "database file",
    "pages in the middle of the copy's database overwritten, hub restarted",
)
def db_damaged(c: copy.Copy, r: Result) -> None:
    c.stop_job("hub")
    keep = c.data / "hub.db.whole"
    con = sqlite3.connect(c.db)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.close()
    shutil.copy2(c.db, keep)
    size = c.db.stat().st_size
    with c.db.open("r+b") as f:
        f.seek(4096 * 3)
        f.write(os.urandom(min(size - 4096 * 4, 4096 * 40)))
    t0 = time.time()
    try:
        c.start_hub(hub_argv(c), DRILL_FAULT=str(c.root / "state" / "fault"))
        ok = copy.wait_for(c.ready, 420, 5)
        c.note_family("hub")
        body = c.answer()[1]
        r.detected = "see says" if ok is None else "NOT noticed: the hub reads as ready"
        r.recovered = "no (it does not put a good copy back)"
        r.says = said_since(c, t0) + (f"; /readyz: {body.get('late')}" if body.get("late") else "")
        r.colour = RED
        r.note = "no restore by itself (G3); " + (
            "the damaged hub answers /readyz as ready"
            if ok is not None
            else "the hub does not come up"
        )
    finally:
        c.stop_job("hub")
        for extra in ("-wal", "-shm"):
            c.db.with_name(c.db.name + extra).unlink(missing_ok=True)
        shutil.copy2(keep, c.db)


# ---------------------------------------------------------------------------------------------------------------- alarm


@row(
    "hub-gone",
    "hub (8700)",
    "the hub switched off for 10 minutes (nothing restarts it: its job is unloaded)",
)
def hub_gone(c: copy.Copy, r: Result) -> None:
    t0 = time.time()
    c.stop_job("hub")
    first = copy.wait_for(lambda: bool(c.alarms and c.alarms.since(t0)), 420, 2)
    r.detected = (
        f"{first:.0f} s (heartbeat: 3 failed checks)" if first is not None else "not within 420 s"
    )
    time.sleep(max(0, 600 - (time.time() - t0)))
    r.says = said_since(c, t0)
    r.recovered = "no: a job that is not loaded is taken as stopped on purpose"
    r.colour = GREEN if first is not None else RED
    r.note = "green for being told once; coming back needs whoever unloaded it"


@row(
    "alarm-down",
    "off-site alarm (ntfy)",
    "the alarm address refuses everything while the hub is gone",
)
def alarm_down(c: copy.Copy, r: Result) -> None:
    assert c.alarms
    t0 = time.time()
    c.alarms.refusing = True
    c.stop_job("hub")
    time.sleep(260)  # three checks and one more
    c.alarms.refusing = False
    back = time.time()
    told = copy.wait_for(lambda: bool(c.alarms and c.alarms.since(back)), 200, 2)
    r.detected = "the send fails (heartbeat sees the HTTP code)"
    r.recovered = (
        f"sent {time.time() - t0:.0f} s after the fault, once the address took it again"
        if told is not None
        else "never sent"
    )
    r.says = said_since(c, back)
    r.colour = GREEN if told is not None else RED
