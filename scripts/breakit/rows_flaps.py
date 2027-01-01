"""PHASE 5: a hub that does not stay up, and a clock that jumps."""

from __future__ import annotations

import time

from scripts.breakit import copy
from scripts.breakit.rows import GREEN, RED, Result, keeper_lines, row, said_since, service_pid

SAID = "keeps restarting"


def _dies(c: copy.Copy, r: Result, after_s: int, limit_s: float) -> None:
    """Every start of the hub ends itself `after_s` seconds later, until the file is taken away."""
    import os
    import signal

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
