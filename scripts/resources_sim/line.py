"""The job line over made-up and recorded days: `hub_teams.jobs`'s own `_rank` (the order that decides today) and `_line_rank`
(the order by card) choose, on a made-up clock, which waiting job takes a free slot. The rules below are the approved ones, written
out again here, and every pick of the new order is held to them.

Recorded days (`waits.jsonl`) say who queued what when and how long it ran; no card, urgency or release is in them, so those are
drawn from the seed and said so in the output."""

from __future__ import annotations

import contextlib
import heapq
import json
import os
import random
import re
import statistics
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from hub_teams import jobs
from scripts.resources_sim import frame

AGE_S = 3600
T0 = 1_800_000_000.0
SLOTS = 2
MEAN_RUNS_S = 450  # of the made-up jobs
SHA = "ab" * 20
TEAM = re.compile(r"-(engineer|lead|eng)-?\d*$")


@dataclass
class Job:
    at: float
    runs: float
    who: str
    team: str
    kind: str = "rest"  # urgent-ayman | urgent-lead | release | waited | rest
    waited_s: dict[str, float] = field(default_factory=dict)  # order -> how long it waited

    @property
    def long(self) -> bool:
        return self.runs >= jobs.LONG_S


def team_of(who: str) -> str:
    return "agent-hub" if who == "lead" else TEAM.sub("", who)


def _entry(n: int, j: Job) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The ticket as the queue would hold it, and what line.json would say of its card."""
    entry = {"who": j.who, "long": j.long, "card": f"c{n}"}
    if j.kind == "release":
        entry |= {"turn": j.team, "sha": SHA}
    mark = {"urgent-ayman": "owner", "urgent-lead": "lead"}.get(j.kind, "")
    return entry, {"team": j.team, "urgent": mark, "waited": j.kind == "waited"}


def _rule(j: Job, now: float, served: dict[str, float], order: int) -> tuple[Any, ...]:
    """The approved order, on its own: smallest goes first."""
    turn = served.get(j.team, 0.0)
    if j.kind == "urgent-ayman":
        return (0, 0, 0.0, j.at, order)
    if j.kind == "urgent-lead":
        return (0, 1, 0.0, j.at, order)
    if now - j.at >= AGE_S:
        return (1, 0, 0.0, j.at, order)
    if j.kind == "release":
        return (2, 0, turn, j.at, order)
    if j.kind == "waited":
        return (3, 0, turn, j.at, order)
    return (4, int(j.long), turn, j.at, order)


@contextlib.contextmanager
def _made_up_queue(state: Path) -> Iterator[None]:
    """`jobs` finds its folder in the environment: the made-up one while the day plays, then whatever was there before."""
    before = os.environ.get("AGENT_JOBS_DIR")
    os.environ["AGENT_JOBS_DIR"] = str(state)
    try:
        yield
    finally:
        if before is None:
            del os.environ["AGENT_JOBS_DIR"]
        else:
            os.environ["AGENT_JOBS_DIR"] = before


def run(day: list[Job], order: str, module: ModuleType, state: Path, result: frame.Result | None, seed: int, slots: int = SLOTS) -> None:  # fmt: skip
    """Play the day under one order: "old" or "new". `result` given: every pick of the new order is held to the rules."""
    now, free, ending = 0.0, slots, []
    waiting: dict[Path, int] = {}
    served: dict[str, float] = {}
    arrivals = sorted(range(len(day)), key=lambda n: day[n].at)
    entries = [_entry(n, j) for n, j in enumerate(day)]
    line = {
        "cards": {e["card"]: card for e, card in entries},
        "branches": {},
        "members": {j.who: j.team for j in day},
    }
    for team in {
        j.team for j in day if j.kind == "release"
    }:  # its lead holds the turn to ship for that commit
        holder = {"holder": {"kind": "hold", "until": 4e9, "sha": SHA, "who": team}}
        (state / f"turn-{team}.json").write_text(json.dumps(holder))
    before, module.clock = module.clock, lambda: now  # type: ignore[attr-defined]
    at = 0
    while at < len(arrivals) or waiting:
        next_in = day[arrivals[at]].at if at < len(arrivals) else float("inf")
        next_out = ending[0] if ending else float("inf")
        now = min(next_in, next_out)
        if next_out <= next_in:
            heapq.heappop(ending)
            free += 1
        else:
            n = arrivals[at]
            at += 1
            # the ticket's name as `jobs.run` makes it; no such process exists, so none counts as stopped
            waiting[state / f"{int(day[n].at * 1e9):020d}.{900000 + n}"] = n
        while free and waiting:
            if order == "old":
                pick = min(waiting, key=lambda p: module._rank(p, day[waiting[p]].long))  # noqa: SLF001
            else:
                pick = min(
                    waiting,
                    key=lambda p: module._line_rank(p, entries[waiting[p]][0], line, served)[0],
                )  # noqa: SLF001
                if result is not None:
                    result.steps += 1
                    right = min(waiting.values(), key=lambda n: _rule(day[n], now, served, n))
                    got = waiting[pick]
                    if _rule(day[got], now, served, 0)[:4] != _rule(day[right], now, served, 0)[:4]:
                        result.add(seed, now - T0, f"picked {day[got].kind} waiting {(now - day[got].at) / 60:.0f} min over {day[right].kind} waiting {(now - day[right].at) / 60:.0f} min")  # fmt: skip
            n = waiting.pop(pick)
            j = day[n]
            j.waited_s[order] = now - j.at
            served[j.team] = now
            heapq.heappush(ending, now + j.runs)
            free -= 1
    module.clock = before  # type: ignore[attr-defined]


def made_up(seed: int) -> list[Job]:
    rng = random.Random(seed)  # noqa: S311
    teams = [f"team-{i}" for i in range(rng.randint(1, 4))]
    busy = rng.uniform(0.3, 1.2)  # how much work arrives against what two slots can do
    out, at = [], T0
    while at < T0 + 8 * 3600:
        team = rng.choice(teams)
        runs = rng.choice((rng.uniform(5, 90), rng.uniform(60, 420), rng.uniform(600, 1500)))
        burst = rng.random() < 0.05  # everybody hands in at once
        for _ in range(rng.randint(4, 12) if burst else 1):
            out.append(
                Job(at + rng.uniform(0, 5), runs, f"{team}-engineer-{rng.randint(1, 3)}", team)
            )
        at += rng.expovariate(busy * SLOTS / (MEAN_RUNS_S * 1.35))  # 1.35: what the bursts add
    _draw(out, rng)
    return out


def _draw(day: list[Job], rng: random.Random) -> None:
    for j in day:
        j.kind = rng.choices(
            ("rest", "waited", "release", "urgent-lead", "urgent-ayman"), (76, 15, 5, 3, 1)
        )[0]


def day(seed: int, state: Path, result: frame.Result, module: ModuleType = jobs) -> None:
    played = made_up(seed)
    with _made_up_queue(state):
        run(played, "new", module, state, result, seed)
    result.count("jobs", len(played))
    if any("new" not in j.waited_s for j in played):
        result.add(seed, 0, "a job never started")
    for j in played:
        if j.waited_s.get("new", 0) >= AGE_S:
            result.count("waited over an hour")


def recorded(waits: Path) -> list[Job]:
    """The finished test and build jobs of the host's own record."""
    got: dict[tuple[str, float], Job] = {}
    with waits.open(errors="replace") as f:
        for line in f:
            try:
                row = json.loads(line)
                if row["lane"] in ("test", "build") and "ended" in row:
                    who = str(row["who"])
                    got[who, row["queued"]] = Job(float(row["queued"]), max(0.0, row["ended"] - row["started"]), who, team_of(who))  # fmt: skip
            except (ValueError, KeyError, TypeError):
                continue
    return sorted(got.values(), key=lambda j: j.at)


def side_by_side(played: list[Job], state: Path, seed: int = 0, slots: int = SLOTS) -> tuple[list[str], frame.Result]:  # fmt: skip
    """The recorded jobs under both orders with this many slots: waits by kind, in minutes."""
    _draw(played, random.Random(seed))  # noqa: S311
    result = frame.Result()
    with _made_up_queue(state):
        run(played, "old", jobs, state, None, seed, slots)
        run(played, "new", jobs, state, result, seed, slots)
    rows = [
        f"{len(played)} recorded jobs, {slots} slot(s); urgent, release and waited-on are drawn (seed {seed}), the record has none"
    ]
    rows.append(
        "kind          jobs    old: median  9 in 10  longest    new: median  9 in 10  longest"
    )
    groups = {
        "urgent": lambda j: j.kind.startswith("urgent"), "release": lambda j: j.kind == "release",
        "waited on": lambda j: j.kind == "waited", "rest, short": lambda j: j.kind == "rest" and not j.long,
        "rest, long": lambda j: j.kind == "rest" and j.long, "all": lambda j: True,
    }  # fmt: skip
    for name, wanted in groups.items():
        cells = []
        for order in ("old", "new"):
            w = sorted(j.waited_s[order] / 60 for j in played if wanted(j))
            cells.append(
                (statistics.median(w), w[int(0.9 * (len(w) - 1))], w[-1]) if w else (0.0, 0.0, 0.0)
            )
        n = sum(1 for j in played if wanted(j))
        rows.append(f"{name:12} {n:5}        {cells[0][0]:6.1f}  {cells[0][1]:7.1f}  {cells[0][2]:7.1f}         {cells[1][0]:6.1f}  {cells[1][1]:7.1f}  {cells[1][2]:7.1f}")  # fmt: skip
    return rows, result


# name -> (the module's own text, what it is broken into)
FAULTS: dict[str, tuple[str, str]] = {
    "waiting an hour no longer counts": ('if clock() - stamp >= _setting("AGENT_JOBS_AGE_S", AGE_S, 60, 10**6):', "if False:"),
    "Ayman's mark is not first": ('int(mark != "owner"),', "0,"),
    "the release is behind the rest": ('return (2, 0, turn, stamp), "release"', 'return (5, 0, turn, stamp), "release"'),
    "waited-on cards count for nothing": ('if card.get("waited"):', "if False:"),
    "long before short": ('return (4, long, turn, stamp)', 'return (4, 1 - long, turn, stamp)'),
    "teams do not take turns": ("float(\n        served.get(", "0.0 * float(\n        served.get("),
}  # fmt: skip
