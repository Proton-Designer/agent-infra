"""The cheap readings, taken every 10 seconds: two short commands and a few kernel calls. Every figure may be None."""

from __future__ import annotations

import ctypes
import functools
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from hub_teams import host_metrics

Run = Callable[[list[str]], str]
SYSCTL = ("kern.memorystatus_vm_pressure_level", "vm.swapusage", "hw.memsize", "hw.ncpu", "kern.maxprocperuid",
          "kern.num_files", "kern.maxfiles")  # fmt: skip


@dataclass(frozen=True)
class Reading:
    at: float
    pressure: int | None = None
    mem_total: int | None = None
    mem_free: int | None = None  # free for work: free + cache the system gives back
    compressor: int | None = None
    swap_used: int | None = None
    swapins: int | None = None  # pages since boot
    swapouts: int | None = None
    disk_free: int | None = None
    disk_total: int | None = None
    load: float | None = None
    cores: int | None = None
    procs: int | None = None
    proc_limit: int | None = None
    files: int | None = None  # open files, the whole machine
    file_limit: int | None = None


@functools.lru_cache(maxsize=1)
def _libproc() -> ctypes.CDLL:
    return ctypes.CDLL("/usr/lib/libproc.dylib")


def count_processes() -> int | None:
    """How many processes this user runs, without starting one."""
    try:
        buf = (ctypes.c_int * 16384)()
        n = _libproc().proc_listpids(4, os.getuid(), buf, ctypes.sizeof(buf))  # PROC_UID_ONLY
    except (OSError, AttributeError):
        return None
    return sum(1 for pid in buf[: n // 4] if pid) or None if n > 0 else None


def parse_swaps(vm_stat: str) -> tuple[int | None, int | None]:
    def one(name: str) -> int | None:
        m = re.search(rf"^{name}:\s*(\d+)\.", vm_stat, re.MULTILINE)
        return int(m[1]) if m else None

    return one("Swapins"), one("Swapouts")


def read(
    at: float,
    run: Run = host_metrics._run,
    disk: Callable[[], Any] = lambda: shutil.disk_usage("/"),
    load: Callable[[], tuple[float, float, float]] = os.getloadavg,
    procs: Callable[[], int | None] = count_processes,
) -> Reading:
    got: dict[str, Any] = {}
    lines = run(["/usr/sbin/sysctl", "-n", *SYSCTL]).strip().splitlines()
    if len(lines) == len(SYSCTL):  # one unknown name shifts every line: then none is believed
        level, swap, mem, cores, limit, files, file_limit = (x.strip() for x in lines)
        for key, value in (("pressure", level), ("mem_total", mem), ("cores", cores), ("proc_limit", limit), ("files", files), ("file_limit", file_limit)):  # fmt: skip
            if value.isdigit():
                got[key] = int(value)
        got["swap_used"] = host_metrics.parse_swapusage(swap).get("used")
    vm = run(["/usr/bin/vm_stat"])
    if classes := host_metrics.parse_vm_stat(vm):
        got["compressor"] = classes["compressed"]
        got["mem_free"] = classes["free"] + classes["cache"]
    got["swapins"], got["swapouts"] = parse_swaps(vm)
    try:
        d = disk()
        got["disk_free"], got["disk_total"] = d.free, d.total
    except OSError:
        pass
    try:
        got["load"] = round(load()[0], 2)
    except OSError:
        pass
    got["procs"] = procs()
    return Reading(at, **got)
