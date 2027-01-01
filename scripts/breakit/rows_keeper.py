"""THE KEEPER (phase 3): what only it repairs, and the two that watch each other, keeper and heartbeat."""

from __future__ import annotations

import os
import signal
import subprocess
import time

from scripts.breakit import copy
from scripts.breakit.rows import (
    GREEN,
    RED,
    Result,
    came_back,
    keeper_lines,
    row,
    said_since,
    service_pid,
)


def _short(lines: list[str]) -> str:
    return "; ".join(x.split(" (")[0] for x in lines)[:200]


def _wake(pids: list[int]) -> None:
    for pid in pids:
        if copy.ledger.started_at(pid) is not None:
            os.kill(pid, signal.SIGCONT)


@row(
    "hub-and-wrapper-hang",
    "hub (8700)",
    "the hub AND ops/supervise.py above it frozen: TERM reaches nothing",
)
def hub_and_wrapper_hang(c: copy.Copy, r: Result) -> None:
    family = c.family("hub")
    old, wrapper = service_pid(c), family[-2]
    t0, before = time.time(), len(keeper_lines(c))
    os.kill(wrapper, signal.SIGSTOP)
    os.kill(old, signal.SIGSTOP)
    try:
        back = came_back(c, r, t0, old, 420)
        lines = keeper_lines(c)[before:]
        r.detected = _short(lines) or "not by the keeper"
        r.says = said_since(c, t0)
        killed = any(x.startswith("hub: kill") for x in lines)
        r.colour = GREEN if back and killed and copy.ledger.started_at(wrapper) is None else RED
    finally:
        _wake([wrapper, old])


@row(
    "hub-forgotten",
    "hub (8700)",
    "the hub's job unloaded by hand and forgotten (no off-note)",
)
def hub_forgotten(c: copy.Copy, r: Result) -> None:
    before = len(keeper_lines(c))
    c.stop_job("hub", note=False)
    t0 = time.time()
    took = copy.wait_for(c.up, 360, 2)
    c.note_family("hub")
    r.detected = _short(keeper_lines(c)[before:]) or "not by the keeper"
    r.recovered = f"{took:.0f} s" if took is not None else "not within 360 s"
    r.says = said_since(c, t0)
    r.colour = GREEN if took is not None else RED


def _running(c: copy.Copy, job: str, word: str) -> int | None:
    """The process of a periodic job that is at work this moment, by the words of its command."""
    for pid in reversed(c.family(job)):
        got = subprocess.run(
            ["/bin/ps", "-ww", "-o", "command=", "-p", str(pid)],
            capture_output=True, text=True, timeout=10, check=False,
        ).stdout  # fmt: skip
        if word in got:
            return pid
    return None


def _freeze_a_run(c: copy.Copy, job: str, word: str, limit_s: float = 200) -> int:
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        if pid := _running(c, job, word):
            os.kill(pid, signal.SIGSTOP)
            c.ledger.process(pid, job)
            return pid
        time.sleep(0.02)
    raise RuntimeError(f"no run of {job} was caught")


def _age_of(path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


@row("keeper-hang", "keeper", "one run of the keeper frozen (SIGSTOP)")
def keeper_hang(c: copy.Copy, r: Result) -> None:
    beat = c.data / "run" / "beats" / "keeper.json"
    if copy.wait_for(beat.exists, 150, 2) is None:
        raise RuntimeError("the copy's keeper never finished a run")
    pid = _freeze_a_run(c, "keeper", "keeper_run.py")
    t0 = time.time()
    try:
        took = copy.wait_for(lambda: _age_of(beat) > t0 + 5, 660, 2)
        state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, timeout=10, check=False).stdout.strip()  # fmt: skip
        asked = [x for x in _lines(c, "heartbeat.log") if "the keeper has not run" in x]
        assert c.alarms
        told = [body for _, body in c.alarms.since(t0) if "repairs the hub" in body]
        r.detected = "by the heartbeat: no run for 5 minutes" if told else "not told"
        r.recovered = f"{took:.0f} s" if took is not None else "not within 660 s: it stays frozen"
        r.says = said_since(c, t0)
        # what ended the frozen run: a new run alone proves nothing while the old one still stands there
        r.note = (
            f"frozen run {'gone' if not state else 'still there, ' + state}; the heartbeat asked for a start {len(asked)} time(s). "  # fmt: skip
            "The run's own 45 s alarm ends it; the heartbeat's restart of a keeper that stays away has no row"
        )
        r.colour = GREEN if took is not None and not state else RED
    finally:
        _wake([pid])


def _lines(c: copy.Copy, name: str) -> list[str]:
    try:
        return (c.logs / name).read_text().splitlines()
    except OSError:
        return []


@row("heartbeat-hang", "heartbeat", "one run of scripts/heartbeat.sh frozen (SIGSTOP)")
def heartbeat_hang(c: copy.Copy, r: Result) -> None:
    beat = c.data / "heartbeat" / "beat"
    if copy.wait_for(beat.exists, 150, 2) is None:
        raise RuntimeError("the copy's heartbeat never finished a run")
    pid = _freeze_a_run(c, "heartbeat", "heartbeat.sh")
    t0, before = time.time(), len(keeper_lines(c))
    try:
        took = copy.wait_for(lambda: _age_of(beat) > t0 + 5, 540, 2)
        r.detected = _short(keeper_lines(c)[before:]) or "not by the keeper"
        r.recovered = f"{took:.0f} s" if took is not None else "not within 540 s"
        r.says = said_since(c, t0)
        r.colour = GREEN if took is not None else RED
    finally:
        _wake([pid])


@row(
    "repair-does-not-hold",
    "hub (8700)",
    "the hub freezes again after every restart: the keeper must give up and say so once",
)
def repair_does_not_hold(c: copy.Copy, r: Result) -> None:
    before, t0 = len(keeper_lines(c)), time.time()
    frozen = [service_pid(c)]
    os.kill(frozen[-1], signal.SIGSTOP)

    def terms() -> int:
        # the restarts themselves: "it answers again" and "the repair did not help" are notes about one, with the same step
        return sum(x.startswith("hub: term (it has not answered") for x in keeper_lines(c)[before:])

    def told() -> list[str]:
        assert c.alarms
        return [body for _, body in c.alarms.since(t0) if "did not help" in body]

    def again() -> bool:
        family = c.family("hub")
        if (
            len(family) >= 3
            and family[-1] not in frozen
            and copy.ledger.started_at(frozen[-1]) is None
            and c.up()
        ):
            c.note_family("hub")
            frozen.append(family[-1])
            os.kill(family[-1], signal.SIGSTOP)
        return bool(told())

    try:
        said = copy.wait_for(again, 1500, 2)
        time.sleep(240)  # given up: no third restart, no second message
        r.detected = f"{terms()} restarts, then " + (
            f"given up and told after {said:.0f} s" if said is not None else "no word"
        )
        r.recovered = "no, by design: it tries again every 6 hours"
        r.says = said_since(c, t0)
        r.colour = GREEN if terms() == 2 and len(told()) == 1 else RED
        r.note = "green = two restarts, one message, then quiet"
    finally:
        _wake(frozen)
