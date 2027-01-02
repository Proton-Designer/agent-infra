"""DOES SOMETHING GET SLOWER OR BIGGER (phase 9, M1-M4, A11). Read: the line of numbers a day (ops/measure.py). "Worse": the
middle of the last 7 days is over 1.5 times that of the 28 days before AND over a floor that matters, 3 days running. A day
without the number is not known: it counts neither way, and with too few known days nothing is said. Pure."""

from __future__ import annotations

import statistics
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

FACTOR = 1.5
RECENT, BEFORE, RUNNING = 7, 28, 3  # days
KNOWN_RECENT, KNOWN_BEFORE = 4, 7  # days with the number, at least


def _at(*path: str) -> Callable[[dict], float | None]:
    def get(row: dict) -> float | None:
        v: Any = row
        for key in path:
            v = v.get(key) if isinstance(v, dict) else None
        return float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None

    return get


def _slowest_answer(row: dict) -> float | None:
    got = row.get("answers_ms")
    known = [v for k in got if (v := _at("answers_ms", k)(row)) is not None] if isinstance(got, dict) else []  # fmt: skip
    return max(known, default=None)


@dataclass(frozen=True)
class Number:
    key: str
    words: str  # "<words> got worse"
    unit: str
    floor: float
    get: Callable[[dict], float | None]


NUMBERS = (
    Number("delivery", "message delivery", "s", 30, _at("delivery_s", "half")),
    Number("answers", "the hub's answer time", "ms", 300, _slowest_answer),
    Number("standstill", "the hub's longest standstill", "ms", 1000, _at("stood_still", "longest_ms")),
    Number("database", "the database's size", "MB", 250, _at("sizes_mb", "database")),
    Number("start", "the hub's start time", "s", 15, _at("hub_start_s", "longest_s")),
    Number("turn", "the supervisor's turn", "ms", 2000, _at("supervisor_ms", "half")),
    Number("slow-database", "slow database work", "times a day", 10, _at("slow_database", "n")),
    *(
        Number(f"memory-{name}", f"the memory of {name}", "MB", 300, _at("memory_each_mb", name))
        for name in ("hub", "brain-mcp", "brain-indexer", "team-supervisor", "hub-node")
    ),
)  # fmt: skip


@dataclass(frozen=True)
class Worse:
    key: str
    words: str
    said: str  # the two figures, for the card


def _middle(days: dict[date, float], last: date, n: int, least: int) -> float | None:
    got = [v for i in range(n) if (v := days.get(last - timedelta(days=i))) is not None]
    return statistics.median(got) if len(got) >= least else None


def worse(rows: Iterable[dict], today: date) -> list[Worse]:
    """`rows`: the lines of measures.jsonl. `today`: the day of the look; the newest line is about yesterday."""
    by_day: dict[date, dict] = {}
    for row in rows:
        try:
            by_day[date.fromisoformat(row["day"])] = row
        except (ValueError, KeyError, TypeError):
            continue
    recent = [d for d in by_day if d < today]
    if not recent or today - max(recent) > timedelta(days=2):  # nothing measured lately
        return []
    newest, out = max(recent), []
    for number in NUMBERS:
        days = {d: v for d, row in by_day.items() if (v := number.get(row)) is not None}
        figures = []
        for back in range(RUNNING):
            last = newest - timedelta(days=back)
            now = _middle(days, last, RECENT, KNOWN_RECENT)
            then = _middle(days, last - timedelta(days=RECENT), BEFORE, KNOWN_BEFORE)
            if now is None or then is None or not (now > number.floor and now > FACTOR * then):
                break
            figures.append((now, then))
        if len(figures) == RUNNING:
            now, then = figures[0]
            out.append(Worse(number.key, number.words, f"{now:g} {number.unit} in the middle of the last {RECENT} days; {then:g} {number.unit} in the {BEFORE} days before"))  # fmt: skip
    return out
