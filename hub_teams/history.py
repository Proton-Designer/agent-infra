"""MEMORY-HISTORY: what builds up on this machine, and a word BEFORE it stalls. The hub keeps only the latest health report, so
nothing could say what grows. Lines go to `health.jsonl` in the supervisor's folder (numbers and the short process names of the
machine report, never a command line): every minute from the resources program (hub_teams/resources/), every 5 minutes from the
supervisor when that program is not running. Kept 30 days: every line for 48 h, then one per 5 minutes. When a figure stays over
its line for 15 minutes, Ayman hears once and at most once a day: swap and compressed memory hover around a line by nature, so coming back under it does not
make the next crossing news. It warns only: nothing is stopped or removed.

The lines are first values, to be tuned on a week of samples. The kernel's own pressure level alone warns late: on 31 Dec 2026
it said "normal" while the processes of a 16 GB Mac held 23 GB."""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from hub_teams import host_metrics

EVERY_S = 300.0
RAW_S = 48 * 3600.0  # every line is kept this long
KEEP_S = 30 * 86400.0  # then one per 5 minutes, this long
TAIL_BYTES = 131072  # enough for well over 15 minutes of one-minute lines
HELD = 3  # samples in a row: 15 minutes
REPEAT_S = 86400.0
TOP = 8
GIB = 1024**3
SWAP_GIB = 8.0
COMPRESSOR_SHARE = 0.4  # of RAM
PROCESSES = 1800  # macOS allows one user 2666 here
PRESSURE = 4  # critical. "warn" (2) holds for many minutes during ordinary test runs, when `agent-job` already holds new ones
FILE, SAID = "health.jsonl", "health_alert.json"


def processes() -> int | None:
    """How many processes this user runs."""
    try:
        done = subprocess.run(["/bin/ps", "-U", str(os.getuid()), "-o", "pid="], capture_output=True, text=True, timeout=10, check=False)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return len(done.stdout.split()) or None


def sample(
    collector: host_metrics.Collector,
    at: datetime,
    count: Callable[[], int | None] = processes,
) -> dict[str, Any]:
    """One line of history, from the same reading the machine report makes, with more of the top and the process count."""
    m = collector.collect()
    memory, swap, disk = m.get("memory") or {}, m.get("swap") or {}, m.get("disk") or {}
    out = {
        "at": at.astimezone(UTC).isoformat(timespec="seconds"),
        "uptime_s": m.get("uptime_s"),
        "mem_total": m.get("mem_total"),
        "pressure": m.get("pressure"),
        "free_pct": m.get("free_pct"),
        "compressor": memory.get("compressed"),
        "swap_used": swap.get("used"),
        "disk_free": disk.get("free"),
        "load": (m.get("load") or [None])[0],
        "procs": count(),
    }
    rows = host_metrics.parse_ps(collector.run(["/bin/ps", "-axww", "-o", "pid=,rss=,args="]))
    # every process is asked: one that leaked and was then compressed looks small to `ps`, and it is the one looked for
    out["top"] = host_metrics.top_processes(rows, host_metrics.footprint_of, host_metrics.exe_of, TOP, look=len(rows))  # fmt: skip
    return out


def over(s: dict[str, Any]) -> dict[str, str]:
    """The figures of one sample that are over their line: name -> what to say."""
    out: dict[str, str] = {}
    swap, comp, total = s.get("swap_used"), s.get("compressor"), s.get("mem_total")
    if swap is not None and swap >= SWAP_GIB * GIB:
        out["swap"] = f"swap {swap / GIB:.1f} GB"
    if comp is not None and total and comp >= COMPRESSOR_SHARE * total:
        out["compressor"] = f"compressed memory takes {comp / GIB:.1f} of {total / GIB:.0f} GB"
    if (s.get("pressure") or 1) >= PRESSURE:
        out["pressure"] = "macOS reports critical memory pressure"
    if (s.get("procs") or 0) >= PROCESSES:
        out["procs"] = f"{s['procs']} processes"
    return out


def _at(line: str) -> datetime | None:
    try:
        at = datetime.fromisoformat(json.loads(line)["at"])
    except (KeyError, ValueError, TypeError):
        return None  # a line cut by a stop mid-write
    return at if at.tzinfo else None


def thin(path: Path, now: datetime) -> None:
    """Cuts the file in one swap: nothing older than KEEP_S, and of lines older than RAW_S one per 5 minutes. Read line by line."""
    tmp = path.with_suffix(".tmp")
    bucket = None
    with path.open(errors="replace") as src, tmp.open("w") as out:
        for line in src:
            at = _at(line)
            if at is None or (now - at).total_seconds() > KEEP_S:
                continue
            if (now - at).total_seconds() > RAW_S:
                five = int(at.timestamp() // EVERY_S)
                if five == bucket:
                    continue
                bucket = five
            out.write(line if line.endswith("\n") else line + "\n")
    os.replace(tmp, path)


def tail(path: Path) -> list[dict[str, Any]]:
    """The lines of the newest 15 minutes, oldest first."""
    try:
        with path.open("rb") as f:
            f.seek(max(0, f.seek(0, os.SEEK_END) - TAIL_BYTES))
            lines = f.read().decode(errors="replace").splitlines()
    except OSError:
        return []
    got = [(at, line) for line in lines if (at := _at(line)) is not None]
    if not got:
        return []
    since = got[-1][0] - timedelta(seconds=EVERY_S * HELD)
    return [json.loads(line) for at, line in got if at > since]


def append(path: Path, s: dict[str, Any]) -> list[dict[str, Any]]:
    """Adds the line, thins the file once an hour, returns the newest 15 minutes."""
    before = tail(path)
    with path.open("a") as f:
        if f.tell() and not _ends_a_line(path):
            f.write("\n")  # never glued to a line a stop cut short
        f.write(json.dumps(s, separators=(",", ":")) + "\n")
    if before and before[-1]["at"][:13] != s["at"][:13]:
        thin(path, datetime.fromisoformat(s["at"]))
    return tail(path)


def _ends_a_line(path: Path) -> bool:
    with path.open("rb") as f:
        f.seek(-1, os.SEEK_END)
        return f.read(1) == b"\n"


def text(host: str, newest: list[dict[str, Any]]) -> str | None:
    """The warning, when some figure was over its line in every line of the last 15 minutes: at least HELD of them, spanning 10
    minutes or more (so lines from before a sleep or a stop never count)."""
    if len(newest) < HELD:
        return None
    try:
        first, last = (datetime.fromisoformat(newest[i]["at"]) for i in (0, -1))
    except (KeyError, ValueError, TypeError):
        return None
    if (last - first).total_seconds() < EVERY_S * (HELD - 1) * 0.9:
        return None
    held = set.intersection(*(set(over(s)) for s in newest))
    if not held:
        return None
    said = ", ".join(line for name, line in over(newest[-1]).items() if name in held)
    big = ", ".join(
        f"{p['name']} {p['bytes'] / GIB:.1f} GB" for p in (newest[-1].get("top") or [])[:3]
    )
    biggest = f" Biggest: {big}." if big else ""
    return f"{host} is running out of memory room for 15 minutes: {said}.{biggest} Closing what you do not need helps before it stalls."


def warn(
    folder: Path,
    host: str,
    newest: list[dict[str, Any]],
    now: float,
    send: Callable[[str, dict[str, Any]], None],
) -> bool:
    """True when a warning was sent. The record is on disk: a restart does not say it again."""
    said = folder / SAID
    line = text(host, newest)
    if (
        line is None or now - datetime.fromisoformat(newest[-1]["at"]).timestamp() > EVERY_S * HELD
    ):  # old lines are not news
        return False
    try:
        last = float(json.loads(said.read_text())["at"])
    except (OSError, ValueError, KeyError, TypeError):
        last = 0.0
    if now - last < REPEAT_S:
        return False
    send(line, {"kind": "memory_high", "host": host})
    said.write_text(json.dumps({"at": now}))  # only once it was really sent
    return True


def check(
    folder: Path,
    host: str,
    s: dict[str, Any],
    now: float,
    send: Callable[[str, dict[str, Any]], None],
) -> bool:
    """Records the sample, then warns as above."""
    return warn(folder, host, append(folder / FILE, s), now, send)
