"""RUNAWAY-GUARD B + C: a team may not use the whole machine, and a machine that stays overloaded says so and says who.

B  BUDGET. Team work gets the machine's cores minus a reserve (default 2, as agent-job's rule), split over the teams running on this host.
   A team whose processes stay above its share is slowed first (renice to the lowest priority: nothing is killed), and, if that does not
   bring it back under, paused with a reason (the PAUSE gate denies real-work tools; it resumes by itself after PAUSE_FOR_S). Only
   processes that provably belong to a member (guard.Reaper.owned) are ever touched: never the hub, brain, the supervisor or anything else.
C  WATCH. The load average staying above 2 x cores for LOAD_FOR_S raises an alert that names the busiest processes and, where the guard can
   prove it, the team and member that own them. The supervisor puts it in its machine report; the hub shows it on the machine row and
   tells Ayman (his system DM, pushed).

Pure logic here (decisions from numbers); the supervisor reads the processes and does the acting."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field

RESERVE_CORES = 2  # left free for everything that is not a team
RENICE_AFTER_S = 180.0  # over the share this long: slow it down
PAUSE_AFTER_S = 420.0  # still over this long (it was slowed 4 minutes ago): pause the team
PAUSE_FOR_S = 1800.0
LOAD_FACTOR = 2.0  # alert at a load average above cores x this ...
LOAD_FOR_S = 300.0  # ... for this long
TOP_N = 3


def team_share(cores: int, teams_running: int, override: float = 0.0) -> float:
    """Cores of CPU one team may use: HUB_TEAM_CORES when set, else (cores - reserve) split over the running teams, at least 1."""
    if override > 0:
        return override
    return max(1.0, (cores - RESERVE_CORES) / max(1, teams_running))


def read_cpu() -> dict[int, float]:
    """pid -> CPU in cores (ps %cpu / 100); {} when ps fails."""
    try:
        r = subprocess.run(
            ["ps", "-axo", "pid=,pcpu="],
            capture_output=True,
            text=True,
            timeout=15,
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    out: dict[int, float] = {}
    if r.returncode != 0:
        return out
    for line in r.stdout.split("\n"):
        f = line.split()
        if len(f) == 2 and f[0].isdigit():
            try:
                out[int(f[0])] = float(f[1]) / 100.0
            except ValueError:
                continue
    return out


@dataclass
class Budget:
    """Per team: since when it has been over its share and what was already done about it."""

    over_since: dict[str, float] = field(default_factory=dict)
    slowed: dict[str, float] = field(
        default_factory=dict
    )  # team -> when it was reniced (once per overrun)
    paused: set[str] = field(default_factory=set)

    def step(self, now: float, used: dict[str, float], share: float) -> list[tuple[str, str]]:
        """(team, "renice" | "pause") actions for this sample. `used`: team -> cores in use."""
        acts: list[tuple[str, str]] = []
        for team, cores in used.items():
            if cores <= share:
                for d in (self.over_since, self.slowed):
                    d.pop(team, None)
                self.paused.discard(team)
                continue
            since = self.over_since.setdefault(team, now)
            if team in self.paused:
                continue
            if now - since >= PAUSE_AFTER_S and team in self.slowed:
                self.paused.add(team)
                acts.append((team, "pause"))
            elif now - since >= RENICE_AFTER_S and team not in self.slowed:
                self.slowed[team] = now
                acts.append((team, "renice"))
        for team in [t for t in self.over_since if t not in used]:
            for d in (self.over_since, self.slowed):
                d.pop(team, None)
            self.paused.discard(team)
        return acts


@dataclass
class LoadWatch:
    """True once the 1-minute load average has been above cores x LOAD_FACTOR for LOAD_FOR_S without a dip."""

    since: float | None = None

    def observe(self, now: float, load1: float, cores: int) -> bool:
        if load1 <= cores * LOAD_FACTOR:
            self.since = None
            return False
        if self.since is None:
            self.since = now
        return now - self.since >= LOAD_FOR_S


def alert_text(load1: float, cores: int, minutes: int, hogs: list[dict[str, object]]) -> str:
    """What the hub shows and Ayman is told. `hogs`: the busiest processes, each {owner ("team/member" or ""), name, pct}."""
    parts = []
    for h in hogs[:TOP_N]:
        who = f" ({h['owner']})" if h.get("owner") else " (not a team's)"
        parts.append(f"{h['name']}{who} {h['pct']}%")
    top = "; ".join(parts) or "no single process stands out"
    return f"Load {load1:.0f} on {cores} cores for {minutes}+ min. Busiest: {top}."[:300]


def renice(pids: list[int], value: int = 19) -> list[int]:
    """Lower the priority of these pids (never raises: a process that is gone or not ours is skipped). The ones changed."""
    done = []
    for pid in pids:
        try:
            # already this low or lower (e.g. under nice): leave it, it counts
            if os.getpriority(os.PRIO_PROCESS, pid) < value:
                os.setpriority(os.PRIO_PROCESS, pid, value)
            done.append(pid)
        except (ProcessLookupError, PermissionError, OSError):
            continue
    return done
