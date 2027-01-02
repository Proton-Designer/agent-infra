"""SAY-ONCE: when an alarm may speak, decided in one place for the hub (hub/messages/say_once.py keeps its records) and the hosts.

Per alarm and subject (a machine, an agent, a service) there is one record of what was TOLD, and a good look does not erase it:

  bad    told at once when it was not told in the last 6 hours, when it got worse (a higher `level`) than what was told, or when
         an all-clear went out since: he was just told that it is fine. A second machine or agent is another subject, so it never waits. Otherwise it is counted, and told when the 6 hours are over
         if it is bad then. What stays bad is told once; `remind` says it again after that many seconds
  good   an all-clear is due only for what was told and has stayed good for 15 minutes, and at most once in 6 hours.
         `clear=False` for an alarm that has no all-clear: nothing was said, so the 6 hours hold

`event=True`: each call is a new happening (a crash, a restart), not another look at the same state.
Pure: the caller stores the record it gets back, and only once the message is really out."""

from __future__ import annotations

from datetime import datetime
from typing import Any, NamedTuple

QUIET_S = 6 * 3600.0
SETTLED_S = 15 * 60.0
CLOCK_S = (
    60.0  # a time further ahead than this is a clock that was wrong: it must not silence an alarm
)

# at: when told · level: how bad that was · n, since: how often it happened after that, untold, and from when · good: good from when
# owed: no all-clear was given for it yet · cleared: when the last one was
Record = dict[str, Any]
FIELDS = ("at", "level", "n", "since", "good", "owed", "cleared")


class Said(NamedTuple):
    tell: bool
    record: Record
    times: int = 1  # how often it happened since it was last told, this one included
    since: float = 0.0


def _clean(record: Any, now: float) -> Record:
    """A record that is damaged, or from a clock that was ahead, counts as never told."""
    if not isinstance(record, dict):
        return {}
    r = {k: record[k] for k in FIELDS if isinstance(record.get(k), int | float)}
    for k in ("good", "cleared"):
        if r.get(k, now) > now + CLOCK_S:
            del r[k]
    return r if r.get("at", now + 2 * CLOCK_S) <= now + CLOCK_S else {}


def bad(
    record: Any, now: float, *, level: int = 1, remind: float | None = None, event: bool = False
) -> Said:
    r = _clean(record, now)
    n = int(r.get("n", 0)) + bool(event or not r or "good" in r)
    since = r.get("since", now)
    r.pop("good", None)
    quiet = now - r["at"] if r else 0.0
    # a record of an older version has no level: nothing is worse than it
    if (
        not r
        or level > r.get("level", level)
        or (n and r.get("cleared", r["at"] - 1) >= r["at"])
        or (n and quiet >= QUIET_S)
        or (remind is not None and quiet >= remind)
    ):
        told: Record = {"at": now, "level": level, "owed": 1}
        if "cleared" in r:
            told["cleared"] = r["cleared"]
        return Said(True, told, max(n, 1), since)
    return Said(False, r | ({"n": n, "since": since} if n else {}), n, since)


def good(record: Any, now: float, *, clear: bool = True) -> Said:
    """`tell`: the all-clear is due, and counts as sent. Nothing was told: an empty record, and nothing to store."""
    r = _clean(record, now)
    if not r:
        return Said(False, {})
    since = r.setdefault("good", now)
    due = (
        clear
        and bool(r.get("owed"))
        and now - since >= SETTLED_S
        and now - r.get("cleared", now - QUIET_S) >= QUIET_S
    )
    if due:
        del r["owed"]
        r["cleared"] = now
    return Said(due, r, since=r["at"])


def shaky(record: Any, now: float) -> Record:
    """Not good, and not bad enough to be an alarm: the 15 minutes before an all-clear start again."""
    r = _clean(record, now)
    return r | {"good": now} if "good" in r else r


def told(at: float) -> Record:
    """The record of an alarm that was told before there were records, or whose record is gone."""
    return {"at": at, "owed": 1}


def often(said: Said, clock: str) -> str:
    """Put behind the line of an event: how often it happened while nothing was said. `clock` = `said.since` in words."""
    return f" It happened {said.times} times since {clock}." if said.times > 1 else ""


def local(at: float) -> str:
    return f"{datetime.fromtimestamp(at):%b %-d, %-I:%M %p}"
