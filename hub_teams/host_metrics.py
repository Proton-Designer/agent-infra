"""TASK-203: this machine's health, collected by the team supervisor every 30 s and sent to the hub (PUT /v1/machines/{host}/metrics).

Cheap on purpose: a few sysctl reads, one vm_stat, one `ps`, and CPU from the kernel's tick counters between two samples (no
`top -l 2`, which sleeps a second). Only NUMBERS and short process NAMES leave the machine. A shown name comes ONLY from the
executable the kernel is running (libproc), never from the command line, which holds arguments, paths and rewritten titles; the
command line is only matched to pick a fixed label (which python is the Jarvis listener) and none of its text is ever used. Every
part is optional: a command that fails leaves its fields out rather than failing the report. Parsers are pure so they can be
tested on captured text. Everything here is for macOS; a Linux machine gives the same fields by hub_teams/linux_metrics.py."""

from __future__ import annotations

import ctypes
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

from hub_teams import linux_metrics

PLATFORM = sys.platform
TOP_N = 3
GIB = 1024**3


def _run(args: list[str]) -> str:
    try:
        # errors="replace": `ps` passes other processes' argument bytes through, and one bad byte must not stop the reports
        return subprocess.run(
            args, capture_output=True, encoding="utf-8", errors="replace", timeout=5, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


# ------------------------------------------------------------------------------------------------ parsers
VM_KEYS = {
    "Pages free": "free",
    "Pages active": "active",
    "Pages inactive": "inactive",
    "Pages speculative": "speculative",
    "Pages wired down": "wired",
    "Pages purgeable": "purgeable",
    "Pages occupied by compressor": "compressed",
}


def parse_vm_stat(text: str) -> dict[str, int]:
    """Bytes per class: apps (active), wired, compressed, cache (inactive + purgeable), free (free + speculative)."""
    m = re.search(r"page size of (\d+) bytes", text)
    if not m:
        return {}
    page, pages = int(m[1]), {}
    for line in text.splitlines():
        k, _, v = line.partition(":")
        key = VM_KEYS.get(k.strip())
        if key and v.strip().rstrip(".").isdigit():
            pages[key] = int(v.strip().rstrip("."))
    if "active" not in pages or "wired" not in pages:
        return {}
    b = {k: v * page for k, v in pages.items()}
    return {
        "apps": b["active"],
        "wired": b["wired"],
        "compressed": b.get("compressed", 0),
        "cache": b.get("inactive", 0) + b.get("purgeable", 0),
        "free": b.get("free", 0) + b.get("speculative", 0),
    }


def parse_swapusage(text: str) -> dict[str, int]:
    """`total = 3072.00M  used = 1536.00M  free = 1536.00M  (encrypted)` -> bytes."""
    unit = {"K": 1024, "M": 1024**2, "G": 1024**3}
    out = {}
    for key in ("total", "used"):
        m = re.search(rf"{key} = ([\d.]+)([KMG])", text)
        if m:
            out[key] = int(float(m[1]) * unit[m[2]])
    return out


def parse_boottime(text: str, now: float) -> int | None:
    m = re.search(r"sec = (\d+)", text)
    return max(0, int(now - int(m[1]))) if m else None


def parse_free_pct(text: str) -> int | None:
    m = re.search(r"free percentage:\s*(\d+)%", text)
    return int(m[1]) if m else None


def parse_power(text: str) -> str:
    m = re.search(r"drawing from '([^']+)'", text)
    return {"AC Power": "AC power", "Battery Power": "battery", "UPS Power": "UPS"}.get(
        m[1] if m else "", ""
    )


def process_name(path: str, args: str = "") -> tuple[str, bool]:
    """(name safe to send, is a Claude Code session). `path` is the executable's own path (exe_of); `args` only ever selects one
    of the fixed labels. An unknown process is its executable's file name (an app bundle: the app's name), or "other"."""
    base = os.path.basename(path)
    low = args.lower()
    if base == "claude" or "/claude/versions/" in path or "@anthropic-ai/claude-code" in low:
        return "Claude Code", True
    if base.lower().startswith("python") and "l1_wakeword" in low and "daemon.py" in low:
        return "Jarvis listener", False
    if base.startswith("whisper-server"):
        return "whisper-server", False
    if base == "java" and "neo4j" in low:
        return "Neo4j", False
    if "com.apple.virtualization" in path.lower() or base.startswith("qemu"):
        return "Docker VM", False
    if "docker" in base.lower():
        return "Docker", False
    m = re.search(r"/([^/]+)\.app/Contents/", path)
    name = m[1] if m else base
    return re.sub(r"[^\w .+()-]", "", name).strip()[:40] or "other", False


def top_processes(
    rows: list[tuple[int, int, str]],
    footprint: Callable[[int], int | None],
    exe: Callable[[int], str],
    n: int = TOP_N,
    look: int = 40,
) -> list[dict[str, Any]]:
    """The n biggest by physical footprint (RSS when the footprint cannot be read: another user's process). All Claude Code
    processes are summed into one line. `rows` = (pid, rss_bytes, args)."""
    sizes: dict[str, int] = {}
    sessions = 0
    cc_bytes = 0
    # only the processes that could make the top: asking the kernel for every footprint is not worth it
    big = sorted(rows, key=lambda r: -r[1])[:look]
    # a small-looking Claude session still counts: its command line marks it as worth asking about (exe then decides)
    claude = [r for r in rows if "claude" in r[2].lower()]
    for pid, rss, args in {r[0]: r for r in [*big, *claude]}.values():
        name, is_cc = process_name(exe(pid), args)
        size = footprint(pid) or rss
        if is_cc:
            sessions += 1
            cc_bytes += size
        else:
            sizes[name] = sizes.get(name, 0) + size
    if sessions:
        sizes[f"{sessions} Claude Code session{'s' if sessions != 1 else ''}"] = cc_bytes
    return [{"name": k, "bytes": v} for k, v in sorted(sizes.items(), key=lambda kv: -kv[1])[:n]]


def parse_ps(text: str) -> list[tuple[int, int, str]]:
    rows = []
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]) * 1024, parts[2]))
    return rows


# ------------------------------------------------------------------------------------------------ kernel calls (macOS)
class _RUsage(ctypes.Structure):  # struct rusage_info_v0: the fields up to ri_phys_footprint
    _fields_ = [("ri_uuid", ctypes.c_uint8 * 16)] + [
        (n, ctypes.c_uint64)
        for n in (
            "user_time",
            "system_time",
            "pkg_idle_wkups",
            "interrupt_wkups",
            "pageins",
            "wired_size",
            "resident_size",
            "phys_footprint",
            "proc_start_abstime",
            "proc_exit_abstime",
        )
    ]


def exe_of(pid: int) -> str:
    """The path of the executable the kernel is running for `pid` ("" when it will not say). Never taken from the command line."""
    if PLATFORM == "linux":
        return linux_metrics.exe_of(pid)
    try:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        buf = ctypes.create_string_buffer(4096)
        n = lib.proc_pidpath(pid, buf, len(buf))
        return buf.raw[:n].decode("utf-8", "replace") if n > 0 else ""
    except (OSError, AttributeError):
        return ""


def footprint_of(pid: int) -> int | None:
    if PLATFORM == "linux":
        return linux_metrics.footprint_of(pid)
    try:
        lib = ctypes.CDLL("/usr/lib/libproc.dylib")
        info = _RUsage()
        return (
            int(info.phys_footprint)
            if lib.proc_pid_rusage(pid, 0, ctypes.byref(info)) == 0
            else None
        )
    except (OSError, AttributeError):
        return None


def cpu_ticks() -> tuple[int, int] | None:
    """(busy, total) CPU ticks since boot from host_statistics(HOST_CPU_LOAD_INFO)."""
    if PLATFORM == "linux":
        return linux_metrics.cpu_ticks()
    try:
        lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
        info = (ctypes.c_uint32 * 4)()  # user, system, idle, nice
        count = ctypes.c_uint32(4)
        lib.mach_host_self.restype = ctypes.c_uint32
        if (
            lib.host_statistics(lib.mach_host_self(), 3, ctypes.byref(info), ctypes.byref(count))
            != 0
        ):
            return None
        user, system, idle, nice = info
        busy = user + system + nice
        return busy, busy + idle
    except (OSError, AttributeError):
        return None


def cpu_percent(prev: tuple[int, int] | None, cur: tuple[int, int] | None) -> int | None:
    if not prev or not cur or cur[1] <= prev[1]:
        return None
    return max(0, min(100, round(100 * (cur[0] - prev[0]) / (cur[1] - prev[1]))))


# ------------------------------------------------------------------------------------------------ core services (CONNECTOR-RENAME)
# The LaunchAgents whose state the machine report carries, per machine: (short name shown, the launchd labels any of which counts).
# Down = none of its labels is loaded with a running pid. Names come from THIS table only, never from launchctl's output. The hub
# keeps the same names (hub/machines/service.py CORE_NAMES); a test pins that they agree. This only REPORTS: nothing is restarted.
_HUB_NODE = ("hub-node", ("com.agent-infra.hub-node",))
_SUPERVISOR = ("team-supervisor", ("com.agent-infra.team-supervisor",))
CORE_SERVICES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "mini": (
        ("hub", ("com.agent-infra.hub",)),
        _HUB_NODE,
        ("neo4j", ("com.agent-infra.neo4j", "sh.brew.neo4j", "homebrew.mxcl.neo4j")),
        ("brain-mcp", ("com.agent-infra.brain-mcp",)),
        ("brain-indexer", ("com.agent-infra.brain-indexer",)),
        ("librarian", ("com.agent-infra.librarian",)),
        ("tailscaled", ("com.agent-infra.tailscaled",)),
        _SUPERVISOR,
    ),
    "macbook": (_HUB_NODE, _SUPERVISOR),
}


def parse_launchctl_list(text: str) -> dict[str, bool]:
    """`launchctl list` ("PID<TAB>STATUS<TAB>LABEL", PID is - when loaded but not running) -> {label: running}."""
    out: dict[str, bool] = {}
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] != "PID":
            out[parts[2].strip()] = parts[0].strip().isdigit()
    return out


def services_down(host: str, listing: dict[str, bool]) -> list[str] | None:
    """The short names of this host's core services that are not loaded and running; None = launchctl said
    nothing (an empty listing is not 'everything is down')."""
    core = CORE_SERVICES.get(host, (_HUB_NODE, _SUPERVISOR))  # any other machine is a host of teams
    if not listing:
        return None
    return [name for name, labels in core if not any(listing.get(lb) for lb in labels)]


# ------------------------------------------------------------------------------------------------ the collector
class Collector:
    def __init__(
        self,
        run: Callable[[list[str]], str] = _run,
        clock: Callable[[], float] = time.time,
        host: str = "",
    ) -> None:
        self.run, self.clock, self.host = run, clock, host
        self._static: dict[str, Any] = {}
        self._ticks = cpu_ticks()

    def _sysctl(self, name: str) -> str:
        return self.run(["/usr/sbin/sysctl", "-n", name]).strip()

    def _static_facts(self) -> dict[str, Any]:
        if not self._static and PLATFORM == "linux":
            self._static = linux_metrics.static_facts()
        if not self._static:
            s: dict[str, Any] = {}
            if chip := self._sysctl("machdep.cpu.brand_string"):
                s["chip"] = chip[:60]
            for key, name in (("cores", "hw.ncpu"), ("mem_total", "hw.memsize")):
                if (v := self._sysctl(name)).isdigit():
                    s[key] = int(v)
            if ver := self.run(["/usr/bin/sw_vers", "-productVersion"]).strip():
                s["os"] = f"macOS {ver}"[:30]
            self._static = s
        return self._static

    def _mac(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        up = parse_boottime(self._sysctl("kern.boottime"), self.clock())
        if up is not None:
            out["uptime_s"] = up
        if mem := parse_vm_stat(self.run(["/usr/bin/vm_stat"])):
            out["memory"] = mem
        if swap := parse_swapusage(self._sysctl("vm.swapusage")):
            out["swap"] = swap
        if (level := self._sysctl("kern.memorystatus_vm_pressure_level")).isdigit():
            out["pressure"] = int(level)
        free = parse_free_pct(self.run(["/usr/bin/memory_pressure", "-Q"]))
        if free is not None:
            out["free_pct"] = free
        if power := parse_power(self.run(["/usr/bin/pmset", "-g", "batt"])):
            out["power"] = power
        down = services_down(self.host, parse_launchctl_list(self.run(["/bin/launchctl", "list"])))
        if down is not None:
            out["services"] = {"down": down}  # [] = every core service is running
        return out

    def collect(self) -> dict[str, Any]:
        out = dict(self._static_facts())
        if name := os.environ.get("HUB_MACHINE_NAME", "").strip():
            out["name"] = name[:40]  # what the hub calls this machine
        out |= linux_metrics.readings(self.run) if PLATFORM == "linux" else self._mac()
        ticks = cpu_ticks()
        if (cpu := cpu_percent(self._ticks, ticks)) is not None:
            out["cpu_pct"] = cpu
        self._ticks = ticks
        try:
            out["load"] = [round(x, 2) for x in os.getloadavg()]
        except OSError:
            pass
        try:
            d = shutil.disk_usage("/")
            out["disk"] = {"free": d.free, "total": d.total}
        except OSError:
            pass
        if rows := parse_ps(self.run(["/bin/ps", "-axww", "-o", "pid=,rss=,args="])):
            out["top"] = top_processes(rows, footprint_of, exe_of)
        return out
