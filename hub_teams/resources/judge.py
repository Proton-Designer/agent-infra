"""From readings to words: the forecast, the level and one line per resource. Pure: numbers in, numbers and text out.

The level's triggers are the design page's first values; history sets the real ones. Up at once, down only after 5 calm
minutes. A reading that is missing never lets the level fall."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from hub_teams import history
from hub_teams.resources import docker
from hub_teams.resources.readings import Reading

GIB = 1024**3
LEVELS = ("calm", "busy", "tight", "danger")
DOWN_AFTER_S = 300.0
WARN_FOR_S = 600.0  # "warn" pressure is normal during test runs: it counts only when it lasts
DISK_GIB = {"danger": 10, "tight": 15, "busy": 25}
OVER_FOR_S = (
    history.EVERY_S * history.HELD
)  # swap and compressed memory hover: over their line this long is "tight"
LOAD_FACTOR = 1.5
RUN_OUT_S = 1800.0
WINDOW_S = 1800.0  # the forecast looks at this much
FIT_AFTER_S = 900.0  # ... and says nothing with less
FIT = 0.8  # r squared: below it the line does not fit
STEADY = GIB // 2  # moving less than this over the window is steady


def forecast(points: Sequence[tuple[float, int | None]], falling_runs_out: bool) -> dict[str, Any]:
    """A straight line through (time, bytes). `falling_runs_out`: disk free runs out going down; swap used only grows."""
    got = [(t, float(v)) for t, v in points if v is not None]
    none: dict[str, Any] = {"out_in_s": None, "text": "no forecast"}
    if len(got) < 10 or got[-1][0] - got[0][0] < FIT_AFTER_S:
        return none
    n = len(got)
    mt, mv = sum(t for t, _ in got) / n, sum(v for _, v in got) / n
    st = sum((t - mt) ** 2 for t, _ in got)
    sv = sum((v - mv) ** 2 for _, v in got)
    slope = sum((t - mt) * (v - mv) for t, v in got) / st
    if abs(slope) * (got[-1][0] - got[0][0]) < STEADY:
        return {"out_in_s": None, "text": "steady"}
    if slope * slope * st / sv < FIT:
        return none
    rate = f"{abs(slope) * 3600 / GIB:.1f} GB an hour"
    if not falling_runs_out:
        return {"out_in_s": None, "text": f"{'growing' if slope > 0 else 'shrinking'} {rate}"}
    if slope > 0:
        return {"out_in_s": None, "text": f"freeing {rate}"}
    left = int(got[-1][1] / -slope)
    return {"out_in_s": left, "text": f"full in {_span(left)} at {rate}"}


def _span(s: float) -> str:
    return f"{s / 3600:.0f} h" if s >= 5400 else f"{max(1, round(s / 60))} min"


class Level:
    def __init__(self, name: str | None = None, since: float = 0.0, why: str = "") -> None:
        self.name, self.since, self.why = name if name in LEVELS else None, since, why
        self.warn_since: float | None = None
        self.over_since: dict[str, float] = {}
        self.lower_since: float | None = None
        self.lower_peak: tuple[str, str] = ("calm", "")

    def _stayed_over(self, r: Reading) -> str:
        """What the warning's own lines (`history.over`) say of swap and compressed memory once they stood for 15 minutes. A
        reading that failed neither ends nor starts the time."""
        over = history.over(
            {"swap_used": r.swap_used, "compressor": r.compressor, "mem_total": r.mem_total}
        )
        for name, value in (("swap", r.swap_used), ("compressor", r.compressor)):
            if name in over:
                self.over_since.setdefault(name, r.at)
            elif value is not None and r.mem_total:
                self.over_since.pop(name, None)
        return ", ".join(
            said for name, said in over.items() if r.at - self.over_since[name] >= OVER_FOR_S
        )

    def triggers(
        self, r: Reading, disk_out_s: int | None, docker_free: int | None = None
    ) -> tuple[str, str]:
        """(level, why) that this one reading asks for."""
        stayed = self._stayed_over(r)
        if r.pressure is not None and r.pressure >= 2:
            self.warn_since = self.warn_since if self.warn_since is not None else r.at
        else:
            self.warn_since = None
        disk = None if r.disk_free is None else r.disk_free / GIB
        full = {k: f"{disk:.0f} GB of disk is free (under {v})" for k, v in DISK_GIB.items() if disk is not None and disk < v}  # fmt: skip
        if r.pressure is not None and r.pressure >= 4:
            return "danger", "macOS reports critical memory pressure"
        if "danger" in full:
            return "danger", full["danger"]
        if disk_out_s is not None and disk_out_s <= RUN_OUT_S:
            return "tight", f"the disk is forecast to fill in {_span(disk_out_s)}"
        if "tight" in full:
            return "tight", full["tight"]
        if stayed:
            return "tight", f"for 15 minutes now: {stayed}"
        # never more than tight: "danger" is this Mac's own, and the keeper stops repairing while it lasts
        if docker_free is not None and docker.would(docker_free):
            return "tight", f"Docker's machine has {docker_free // 1024**2} MB free: what starts there may be killed"  # fmt: skip
        if self.warn_since is not None and r.at - self.warn_since >= WARN_FOR_S:
            return "busy", "memory has been tight for 10 minutes"
        if r.load is not None and r.cores and r.load > LOAD_FACTOR * r.cores:
            return "busy", f"work waits for a core: load {r.load:.0f} on {r.cores} cores"
        if "busy" in full:
            return "busy", full["busy"]
        return "calm", "plenty of room"

    def step(
        self, r: Reading, disk_out_s: int | None = None, docker_free: int | None = None
    ) -> dict[str, Any]:
        want, why = self.triggers(r, disk_out_s, docker_free)
        missing = [n for n, v in (("memory", r.pressure), ("disk", r.disk_free)) if v is None]
        rank = LEVELS.index
        if self.name is None:
            if not missing or want != "calm":
                self.name, self.since, self.why = want, r.at, why
        elif rank(want) >= rank(self.name):
            if want != self.name:
                self.since = r.at
            self.name, self.why, self.lower_since = want, why, None
        elif missing:
            self.lower_since = None
        else:
            if self.lower_since is None:
                self.lower_since, self.lower_peak = r.at, (want, why)
            elif rank(want) > rank(self.lower_peak[0]):
                self.lower_peak = (want, why)
            if r.at - self.lower_since >= DOWN_AFTER_S:
                (self.name, self.why), self.since, self.lower_since = self.lower_peak, r.at, None
        if self.name is None:
            return {"name": "unknown", "since": None, "why": f"{' and '.join(missing)} not known"}
        note = f" ({' and '.join(missing)} not known)" if missing else ""
        return {"name": self.name, "since": self.since, "why": self.why + note}


KEYS = (
    "memory",
    "disk",
    "cpu",
    "gpu",
    "procs",
    "files",
    "network",
    "heat",
    "screen",
    "docker",
    "plan",
)  # the design page's ten, and the Docker machine (RM-1c) before the plan


def _row(key: str, used: float | None = None, free: int | None = None, text: str = "not known", unit: str | None = None,
         ahead: dict[str, Any] | None = None) -> dict[str, Any]:  # fmt: skip
    return {"key": key, "used_pct": None if used is None else max(0, min(100, round(used))), "free": free, "unit": unit,
            "text": text, "forecast": ahead or {"out_in_s": None, "text": "no forecast"}}  # fmt: skip


def resources(
    r: Reading, cpu_pct: int | None, weeks: dict[str, float | None], disk: dict[str, Any], swap: dict[str, Any],
    machine: tuple[int, int] | None = None,
) -> list[dict[str, Any]]:  # fmt: skip
    """All eleven, always: one that is not read is "not known". `machine`: the Docker machine's (free, total) memory."""
    got: dict[str, dict[str, Any]] = {}
    if r.mem_total and r.mem_free is not None:
        swapped = "" if r.swap_used is None else f", {r.swap_used / GIB:.1f} GB swapped"
        ahead = {**swap, "text": swap["text"] if swap["text"] in ("steady", "no forecast") else f"swap {swap['text']}"}  # fmt: skip
        got["memory"] = _row("memory", 100 - 100 * r.mem_free / r.mem_total, r.mem_free, f"{r.mem_free / GIB:.1f} GB free for work{swapped}", "bytes", ahead)  # fmt: skip
    if r.disk_total and r.disk_free is not None:
        got["disk"] = _row("disk", 100 - 100 * r.disk_free / r.disk_total, r.disk_free, f"{r.disk_free / GIB:.0f} GB free", "bytes", disk)  # fmt: skip
    if r.load is not None and r.cores:
        got["cpu"] = _row(
            "cpu", cpu_pct, max(0, int(r.cores - r.load)), f"load {r.load:.1f} on {r.cores} cores"
        )
    for key, count, limit, what in (("procs", r.procs, r.proc_limit, "programs"), ("files", r.files, r.file_limit, "open files")):  # fmt: skip
        if count is not None and limit:
            got[key] = _row(key, 100 * count / limit, limit - count, f"{count} of {limit} {what}")
    if (fullest := max((v for v in weeks.values() if v is not None), default=None)) is not None:
        said = "week used: " + ", ".join(
            f"{name} {v:.0f}%" for name, v in weeks.items() if v is not None
        )
        if old := [name for name, v in weeks.items() if v is None]:
            said += f"; not known: {', '.join(old)}"
        got["plan"] = _row("plan", fullest, int(100 - fullest), said[:80])
    if machine:
        free, total = machine
        level = docker.would(free)
        ahead = {"text": "too little for a new database"} if level else {}
        got["docker"] = _row("docker", 100 - 100 * free / total, free, f"{free / GIB:.1f} GB free of {total / GIB:.1f} GB", "bytes", ahead)  # fmt: skip
    return [
        got.get(key) or _row(key, unit="bytes" if key in ("memory", "disk", "docker") else None)
        for key in KEYS
    ]
