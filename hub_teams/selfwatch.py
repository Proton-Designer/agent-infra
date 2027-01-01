"""SUPERVISOR-MEM: the supervisor watches its own memory and cost, so a leak or a swing is seen and never silently eats the machine.

A pass a minute, and every slow one, is a line in the supervisor log (`pass`: rss_mb, ms; hub_teams/runtime.py). Above SOFT_MB the supervisor says so in the machine report to the hub
(the same `alert` line the load alert uses, shown to Ayman and to System, naming the supervisor, never a team); above HARD_MB on
HARD_PASSES passes in a row it logs `supervisor_restart_rss` and exits cleanly: launchd KeepAlive brings it back with a fresh heap (teams
keep running in tmux; the supervisor resumes them from their saved state). Limits: SUPERVISOR_SOFT_MB (500), SUPERVISOR_HARD_MB (1500)."""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass, field

SOFT_MB = float(os.environ.get("SUPERVISOR_SOFT_MB", "500"))
HARD_MB = float(os.environ.get("SUPERVISOR_HARD_MB", "1500"))
HARD_PASSES = 3  # a swing that comes back down within a pass or two is not a reason to restart
MIN_AGE_S = 600.0  # a process younger than this only alerts: a big legitimate state must not restart-loop every 30 s


def rss_mb(pid: int | None = None) -> float:
    """Resident memory now, in MB (`ps`: the peak figure of getrusage would never come down). 0.0 when it cannot be read."""
    try:
        out = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid or os.getpid())],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        return int(out) / 1024.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0.0


@dataclass
class SelfWatch:
    soft_mb: float = SOFT_MB
    hard_mb: float = HARD_MB
    hard_passes: int = HARD_PASSES
    min_age_s: float = MIN_AGE_S
    born: float = field(default_factory=time.monotonic)
    over_hard: int = 0
    alert: str | None = None
    peak_mb: float = field(default=0.0)

    def observe(self, rss: float, pass_ms: float, now: float | None = None) -> str:
        """After a pass: "restart" when the hard limit held for hard_passes passes in a row AND this process is at least min_age_s old
        (a younger one only alerts), else "ok". Sets/clears `alert`."""
        self.peak_mb = max(self.peak_mb, rss)
        self.over_hard = self.over_hard + 1 if rss > self.hard_mb else 0
        if rss > self.soft_mb:
            self.alert = (
                f"Team supervisor is using {rss:.0f} MB (limit {self.soft_mb:.0f} MB; last pass {pass_ms:.0f} ms). "
                f"It restarts itself above {self.hard_mb:.0f} MB."
            )
        else:
            self.alert = None
        age = (time.monotonic() if now is None else now) - self.born
        return "restart" if self.over_hard >= self.hard_passes and age >= self.min_age_s else "ok"
