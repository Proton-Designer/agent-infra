"""The readings of hub_teams/host_metrics.py on a Linux machine: the same fields, from /proc, /sys and systemctl. No reading starts a
program except `systemctl`. What a machine does not have (a battery, a model name, swap) is left out, never guessed. As on a Mac, only
numbers and the executable's own file name leave the machine."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hub_teams import jobs

ROOT = Path("/")
# the user units of integrations/systemd whose state the machine report carries: (short name, unit). Any Linux host runs these two
CORE = (
    ("hub-node", "agent-infra-hub-node.service"),
    ("team-supervisor", "agent-infra-team-supervisor.service"),
)
LIST_UNITS = ["/usr/bin/systemctl", "--user", "list-units", "--type=service", "--all", "--plain", "--no-legend", "--no-pager"]  # fmt: skip


def read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def parse_kb(text: str) -> dict[str, int]:
    """`MemTotal:  16315412 kB` lines (/proc/meminfo, /proc/<pid>/status) -> bytes."""
    return {
        m[1]: int(m[2]) * 1024 for m in re.finditer(r"^(\w+(?:\(\w+\))?):\s+(\d+) kB$", text, re.M)
    }


def memory(mem: dict[str, int]) -> dict[str, int]:
    """Bytes per class, the classes of parse_vm_stat, which add up to the memory of the machine: free; cache (given back when asked
    for: files, without what lives in memory only); wired (the kernel's own); compressed (zswap); apps (the rest)."""
    if not mem.get("MemTotal") or "MemFree" not in mem:
        return {}
    get = mem.get
    free = mem["MemFree"]
    cache = max(0, get("Buffers", 0) + get("Cached", 0) + get("SReclaimable", 0) - get("Shmem", 0))
    wired = get("SUnreclaim", 0) + get("KernelStack", 0) + get("PageTables", 0)
    compressed = get("Zswap", 0)
    return {
        "apps": max(0, mem["MemTotal"] - free - cache - wired - compressed),
        "wired": wired,
        "compressed": compressed,
        "cache": cache,
        "free": free,
    }


def swap(mem: dict[str, int]) -> dict[str, int]:
    if "SwapTotal" not in mem or "SwapFree" not in mem:
        return {}
    return {"total": mem["SwapTotal"], "used": max(0, mem["SwapTotal"] - mem["SwapFree"])}


def parse_ticks(stat: str) -> tuple[int, int] | None:
    """(busy, total) ticks since boot from /proc/stat. Waiting for a disk is idle; guest time is already in user time."""
    m = re.match(r"cpu +((?:\d+ ?)+)", stat)
    if not m:
        return None
    t = [int(x) for x in m[1].split()][:8]  # user nice system idle iowait irq softirq steal
    if len(t) < 4:
        return None
    return sum(t) - sum(t[3:5]), sum(t)


def cpu_ticks(root: Path = ROOT) -> tuple[int, int] | None:
    return parse_ticks(read(root / "proc/stat"))


def exe_of(pid: int, root: Path = ROOT) -> str:
    """The executable the kernel runs for `pid` ("" for another user's). An update replaces a running one: the kernel says so."""
    try:
        return os.readlink(root / f"proc/{pid}/exe").removesuffix(" (deleted)")
    except OSError:
        return ""


def footprint_of(pid: int, root: Path = ROOT) -> int | None:
    """What goes away with the process: its own memory and what of it is swapped out, not the files it shares."""
    kb = parse_kb(read(root / f"proc/{pid}/status"))
    return kb["RssAnon"] + kb.get("VmSwap", 0) if "RssAnon" in kb else None


def os_name(root: Path = ROOT) -> str:
    """`Ubuntu 24.04`, and whether it runs inside Windows."""
    said = dict(re.findall(r'^(\w+)="?([^"\n]*)"?$', read(root / "etc/os-release"), re.M))
    name = f"{said.get('NAME') or 'Linux'} {said.get('VERSION_ID', '')}".strip()
    wsl = "microsoft" in read(root / "proc/sys/kernel/osrelease").lower()
    return (name[:24] + " (WSL)") if wsl else name[:30]


def chip(root: Path = ROOT) -> str:
    """The processor's name; an ARM kernel gives none."""
    m = re.search(r"^model name\s*:\s*(.+)$", read(root / "proc/cpuinfo"), re.M)
    return " ".join(m[1].split())[:60] if m else ""


def power(root: Path = ROOT) -> str:
    """`AC power` or `battery`; "" on a machine that has neither to show."""
    kinds = {"Mains": False, "Battery": False}
    try:
        supplies = sorted((root / "sys/class/power_supply").iterdir())
    except OSError:
        return ""
    for s in supplies:
        if read(s / "scope").strip() == "Device":  # the battery of a mouse
            continue
        kind = read(s / "type").strip()
        if kind == "Mains":
            kinds["Mains"] |= read(s / "online").strip() == "1"
        elif kind == "Battery":
            kinds["Battery"] |= read(s / "status").strip() == "Discharging"
    return "battery" if kinds["Battery"] else "AC power" if kinds["Mains"] else ""


def uptime(root: Path = ROOT) -> int | None:
    m = re.match(r"(\d+)", read(root / "proc/uptime"))
    return int(m[1]) if m else None


def parse_units(text: str) -> dict[str, bool]:
    """`systemctl list-units` (UNIT LOAD ACTIVE SUB DESCRIPTION) -> {unit: running}. Waiting for a restart is not running."""
    return {
        p[0]: p[2:4] == ["active", "running"]
        for p in (line.split(None, 4) for line in text.splitlines())
        if len(p) >= 4
    }


def services_down(listing: dict[str, bool]) -> list[str] | None:
    """None: systemctl said nothing, which is not 'everything is down'."""
    return [name for name, unit in CORE if not listing.get(unit)] if listing else None


def static_facts(root: Path = ROOT) -> dict[str, Any]:
    out: dict[str, Any] = {"os": os_name(root)}
    if name := chip(root):
        out["chip"] = name
    if n := os.cpu_count():
        out["cores"] = n
    if total := parse_kb(read(root / "proc/meminfo")).get("MemTotal"):
        out["mem_total"] = total
    return out


def readings(run: Callable[[list[str]], str], root: Path = ROOT) -> dict[str, Any]:
    """Everything of one report that is read differently than on a Mac."""
    out: dict[str, Any] = {}
    if (up := uptime(root)) is not None:
        out["uptime_s"] = up
    mem = parse_kb(read(root / "proc/meminfo"))
    if classes := memory(mem):
        out["memory"] = classes
    if sw := swap(mem):
        out["swap"] = sw
    level = jobs.linux_pressure(root / "proc/pressure/memory", root / "proc/meminfo")
    if level is not None:
        out["pressure"] = level  # the scale agent-job goes by
    if mem.get("MemTotal") and "MemAvailable" in mem:
        out["free_pct"] = min(100, mem["MemAvailable"] * 100 // mem["MemTotal"])
    if source := power(root):
        out["power"] = source
    down = services_down(parse_units(run(LIST_UNITS)))
    if down is not None:
        out["services"] = {"down": down}
    return out
