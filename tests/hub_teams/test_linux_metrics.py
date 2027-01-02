"""The Machines page readings of a Linux machine, on captured /proc text in a temporary root: what each number is made of, what is
left out when a machine has nothing to show, and that a report is never more than numbers, names and the program's own file name."""

from __future__ import annotations

import os
import sys

import pytest

from hub_teams import host_metrics as h
from hub_teams import linux_metrics as lm

KB = 1024
MEMINFO = """MemTotal:       16000000 kB
MemFree:         2000000 kB
MemAvailable:    9000000 kB
Buffers:          200000 kB
Cached:          6000000 kB
SwapCached:            0 kB
Active(anon):    5000000 kB
Shmem:            500000 kB
SReclaimable:     300000 kB
SUnreclaim:       150000 kB
KernelStack:       20000 kB
PageTables:        30000 kB
Zswap:            100000 kB
SwapTotal:       4000000 kB
SwapFree:        3000000 kB
HugePages_Total:       0
"""
UNITS = """agent-infra-hub-node.service        loaded active     running      Agent Hub: hub-node
agent-infra-team-supervisor.service loaded activating auto-restart Agent Hub: team-supervisor
agent-infra-uv-cache.service        loaded inactive   dead         Agent Hub: limit of uv's cache
"""


@pytest.fixture
def root(tmp_path):
    put(tmp_path, "proc/meminfo", MEMINFO)
    put(tmp_path, "proc/stat", "cpu  100 10 50 800 40 0 5 5 30 0\ncpu0 1 2 3 4\n")
    put(tmp_path, "proc/uptime", "5025.77 19000.10\n")
    put(tmp_path, "proc/cpuinfo", "processor\t: 0\nmodel name\t: Fast  CPU (R) @ 3.00GHz\n")
    put(tmp_path, "proc/sys/kernel/osrelease", "6.8.0-45-generic\n")
    put(tmp_path, "etc/os-release", 'NAME="Ubuntu"\nVERSION_ID="24.04"\nID=ubuntu\n')
    return tmp_path


def put(root, name: str, text: str) -> None:
    (root / name).parent.mkdir(parents=True, exist_ok=True)
    (root / name).write_text(text)


def test_the_classes_of_memory_add_up_to_the_machine(root):
    got = lm.readings(lambda cmd: "", root)
    m = {k: v // KB for k, v in got["memory"].items()}
    assert m == {
        "apps": 7700000,
        "wired": 200000,
        "compressed": 100000,
        "cache": 6000000,  # without what lives in memory only (Shmem): nobody can take that back
        "free": 2000000,
    }
    assert sum(m.values()) == 16000000
    assert got["swap"] == {"total": 4000000 * KB, "used": 1000000 * KB}
    assert got["free_pct"] == 56 and got["uptime_s"] == 5025


def test_cpu_waiting_for_a_disk_is_idle_and_a_guest_is_not_counted_twice(root):
    assert lm.cpu_ticks(root) == (170, 1010)
    assert lm.parse_ticks("cpu  1 2 3\n") is None and lm.parse_ticks("") is None


def test_what_the_machine_is(root):
    facts = lm.static_facts(root)
    assert (facts["os"], facts["chip"]) == ("Ubuntu 24.04", "Fast CPU (R) @ 3.00GHz")
    assert facts["mem_total"] == 16000000 * KB and facts["cores"] >= 1
    put(root, "proc/sys/kernel/osrelease", "6.6.87.2-microsoft-standard-WSL2\n")
    put(root, "proc/cpuinfo", "processor\t: 0\nBogoMIPS\t: 48.00\n")  # an ARM kernel
    facts = lm.static_facts(root)
    assert facts["os"] == "Ubuntu 24.04 (WSL)" and "chip" not in facts


def supply(root, name: str, **files: str) -> None:
    for k, v in files.items():
        put(root, f"sys/class/power_supply/{name}/{k}", v + "\n")


def test_power_is_said_only_where_there_is_something_to_say(root):
    assert lm.power(root) == ""
    supply(root, "mouse", type="Battery", status="Discharging", scope="Device")
    assert lm.power(root) == ""
    supply(root, "AC", type="Mains", online="1")
    supply(root, "BAT0", type="Battery", status="Charging")
    assert lm.power(root) == "AC power"
    supply(root, "BAT0", type="Battery", status="Discharging")
    assert lm.power(root) == "battery"


def test_a_service_that_waits_for_its_restart_is_down_and_silence_is_not(root):
    asked = []
    got = lm.readings(lambda cmd: asked.append(cmd) or UNITS, root)
    assert got["services"] == {"down": ["team-supervisor"]}
    assert asked == [lm.LIST_UNITS]  # the one program a reading starts
    assert lm.services_down(lm.parse_units(UNITS.replace("activating auto-restart", "active running"))) == []  # fmt: skip
    assert lm.services_down(lm.parse_units("x.service loaded active running X\n")) == [
        "hub-node",
        "team-supervisor",
    ]
    assert "services" not in lm.readings(lambda cmd: "", root)


def test_a_process_is_its_own_memory_and_its_real_program(root):
    put(root, "proc/7/status", "Name:\tx\nVmRSS:\t900 kB\nRssAnon:\t300 kB\nRssFile:\t600 kB\nVmSwap:\t50 kB\n")  # fmt: skip
    (root / "proc/7/exe").symlink_to("/opt/tool/bin/claude (deleted)")
    assert lm.footprint_of(7, root) == 350 * KB and lm.exe_of(7, root) == "/opt/tool/bin/claude"
    put(root, "proc/8/status", "Name:\tkthreadd\n")
    assert lm.footprint_of(8, root) is None and lm.exe_of(8, root) == ""
    assert lm.footprint_of(9, root) is None


def test_a_machine_that_shows_nothing_gives_an_empty_report_and_no_error(tmp_path):
    assert lm.readings(lambda cmd: "", tmp_path) == {}
    assert lm.cpu_ticks(tmp_path) is None
    assert set(lm.static_facts(tmp_path)) <= {"os", "cores"}


def test_the_collector_asks_linux_on_linux_and_never_a_tool_of_a_mac(monkeypatch):
    monkeypatch.setattr(h, "PLATFORM", "linux")
    asked: list[str] = []

    def run(cmd: list[str]) -> str:
        asked.append(cmd[0])
        return UNITS if cmd == lm.LIST_UNITS else ""

    h.Collector(host="workbench", run=run).collect()
    assert asked == ["/usr/bin/systemctl", "/bin/ps"]


@pytest.mark.skipif(sys.platform != "linux", reason="reads the real /proc of this machine")
def test_the_real_machine_gives_every_reading_a_page_needs():
    got = h.Collector(host="workbench").collect()
    assert {"os", "cores", "mem_total", "uptime_s", "memory", "free_pct", "disk", "top"} <= set(got)
    assert sum(got["memory"].values()) == pytest.approx(got["mem_total"], rel=0.02)
    assert 0 < got["free_pct"] <= 100
    assert os.path.basename(lm.exe_of(os.getpid())).startswith("python")
    own = lm.footprint_of(os.getpid())
    assert own and own > 1024**2
