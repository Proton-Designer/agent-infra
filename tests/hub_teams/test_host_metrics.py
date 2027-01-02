"""TASK-203: the collector's parsers on captured macOS text, process naming (never args), and that reporting never hurts the supervisor."""

from __future__ import annotations

import pytest

from hub_teams import host_metrics as h
from tests.hub_teams.fakes import FakeHub


@pytest.fixture(autouse=True)
def on_a_mac(request, monkeypatch):
    """These are the readings of a Mac, wherever the tests run; tests/hub_teams/test_linux_metrics.py has the others."""
    if "macos" not in request.keywords:
        monkeypatch.setattr(h, "PLATFORM", "darwin")


VM = """Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                                5230.
Pages active:                            311240.
Pages inactive:                          305512.
Pages speculative:                         7365.
Pages throttled:                              0.
Pages wired down:                        115687.
Pages purgeable:                           5120.
"Translation faults":                  90122112.
Pages stored in compressor:              190000.
Pages occupied by compressor:             61771.
"""


def test_vm_stat():
    m = h.parse_vm_stat(VM)
    page = 16384
    assert m == {
        "apps": 311240 * page,
        "wired": 115687 * page,
        "compressed": 61771 * page,
        "cache": (305512 + 5120) * page,
        "free": (5230 + 7365) * page,
    }
    assert h.parse_vm_stat("nonsense") == {}


def test_sysctl_and_friends():
    assert h.parse_swapusage("total = 3072.00M  used = 1536.50M  free = 1535.50M  (encrypted)") == {
        "total": 3072 * 1024**2,
        "used": int(1536.5 * 1024**2),
    }
    assert h.parse_swapusage("") == {}
    assert h.parse_boottime("{ sec = 1000, usec = 12 } Wed Nov 25 15:00:00 2026", 5000) == 4000
    assert (
        h.parse_free_pct(
            "The system has 17179869184 ...\nSystem-wide memory free percentage: 61%\n"
        )
        == 61
    )
    assert h.parse_power("Now drawing from 'AC Power'\n -InternalBattery") == "AC power"
    assert h.parse_power("Now drawing from 'Battery Power'") == "battery"
    assert (
        h.cpu_percent((100, 1000), (150, 1100)) == 50
        and h.cpu_percent((1, 2), (1, 2)) is None
        and h.cpu_percent(None, (1, 2)) is None
    )


def test_known_processes_get_friendly_names():
    n = h.process_name
    jarvis = "/Users/x/dev/jarvis/l1_wakeword/.venv/bin/python /Users/x/dev/jarvis/l1_wakeword/daemon.py --live-deliver"
    assert n("/Users/x/.local/share/uv/python/cpython-3.13/bin/python3.13", jarvis) == (
        "Jarvis listener",
        False,
    )
    assert n("/usr/bin/grep", "grep l1_wakeword daemon.py") == (
        "grep",
        False,
    )  # not python: not the listener
    assert n(
        "/opt/homebrew/Cellar/whisper.cpp/1.9/bin/whisper-server", "whisper-server -m m.bin"
    ) == ("whisper-server", False)
    assert n(
        "/opt/homebrew/Cellar/openjdk@21/bin/java", "java -cp neo4j-server.jar org.neo4j.server"
    ) == ("Neo4j", False)
    assert n("/Users/x/.local/share/claude/versions/2.1.332", "claude --resume abc") == (
        "Claude Code",
        True,
    )
    assert n("/opt/homebrew/bin/node", "node /x/@anthropic-ai/claude-code/cli.js") == (
        "Claude Code",
        True,
    )
    edge = "/Applications/Microsoft Edge.app/Contents/Frameworks/F.framework/Helpers/Microsoft Edge Helper.app/Contents/MacOS/x"
    assert n(edge, "x --user-data-dir=/secret") == ("Microsoft Edge", False)
    assert n("/usr/bin/python3", "python3 /home/x/secret-script.py --token abc") == (
        "python3",
        False,
    )
    assert n("", "anything --at all") == ("other", False)


@pytest.mark.macos  # libproc
def test_the_executable_comes_from_the_kernel():
    import os

    assert (
        os.path.basename(h.exe_of(os.getpid())).lower().startswith("python")
        and h.exe_of(2**22) == ""
    )


def test_a_bad_byte_from_a_command_is_replaced_not_fatal():
    assert "\ufffd" in h._run(["/usr/bin/printf", "caf\\351 ok"])


def test_top_sums_claude_sessions_and_uses_footprint():
    rows = [
        (1, 100, "claude --resume a"),
        (2, 200, "claude"),
        (3, 500, "whisper-server"),
        (4, 50, "-zsh"),
        (5, 400, "Foo"),
    ]
    paths = {
        1: "/x/claude",
        2: "/x/claude",
        3: "/x/whisper-server",
        4: "/bin/zsh",
        5: "/Applications/Foo.app/Contents/MacOS/Foo",
    }
    top = h.top_processes(rows, lambda pid: {3: 900}.get(pid), lambda pid: paths[pid])
    assert top == [
        {"name": "whisper-server", "bytes": 900},
        {"name": "Foo", "bytes": 400},
        {"name": "2 Claude Code sessions", "bytes": 300},
    ]


def test_collect_survives_every_command_failing_and_is_complete_with_captured_text(monkeypatch):
    monkeypatch.setattr(h, "exe_of", lambda pid: {10: "/x/claude", 11: "/x/whisper-server"}[pid])
    monkeypatch.setattr(h, "footprint_of", lambda _pid: None)
    out = h.Collector(run=lambda _args: "", clock=lambda: 5000.0).collect()
    assert "memory" not in out and "chip" not in out and "top" not in out
    answers = {"machdep.cpu.brand_string": "Apple M6", "hw.ncpu": "12", "hw.memsize": "17179869184", "kern.boottime": "{ sec = 1000, usec = 0 }",
               "vm.swapusage": "total = 3072.00M  used = 1.00M  free = 1.00M", "kern.memorystatus_vm_pressure_level": "2"}  # fmt: skip

    def run(args):
        if args[0].endswith("sysctl"):
            return answers.get(args[-1], "")
        return {"vm_stat": VM, "sw_vers": "27.2.1\n", "memory_pressure": "System-wide memory free percentage: 40%", "pmset": "Now drawing from 'AC Power'",
                "ps": "  10  2000 claude --x\n  11  3000 /x/whisper-server\n", "launchctl": LAUNCHCTL}[args[0].rsplit("/", 1)[-1]]  # fmt: skip

    out = h.Collector(run=run, clock=lambda: 5000.0, host="mini").collect()
    assert out["services"] == {
        "down": ["hub", "brain-mcp", "brain-indexer", "librarian", "tailscaled"]
    }
    assert (
        out["chip"] == "Apple M6"
        and out["os"] == "macOS 27.2.1"
        and out["uptime_s"] == 4000
        and out["pressure"] == 2
    )
    assert (
        out["free_pct"] == 40
        and out["memory"]["apps"] == 311240 * 16384
        and out["power"] == "AC power"
    )
    assert [t["name"] for t in out["top"]] == ["whisper-server", "1 Claude Code session"]


def test_reporting_never_raises_into_the_supervisor():
    from hub_teams.supervisor import TeamSupervisor

    hub = FakeHub()
    logged: list = []
    sup = TeamSupervisor.__new__(TeamSupervisor)
    sup.host, sup.api, sup.log = "mini", hub, lambda *a, **k: logged.append((a, k))
    sup.alert = None  # set by __init__ (RUNAWAY-GUARD C)

    class Col:
        def collect(self):
            return {"cores": 1}

    assert sup.report_machine(Col()) is True and hub.machines == [("mini", {"cores": 1})]  # type: ignore[arg-type]

    class Broken:
        def collect(self):
            raise OSError("boom")

    assert sup.report_machine(Broken()) is False and logged  # type: ignore[arg-type]


# (command line as `ps` shows it, the executable the kernel runs, the only name that may leave the machine)
LEAKS = [
    ("/Users/ay/Documents/Client Acme Merger/bin/tool --x", "/Users/ay/Documents/Client Acme Merger/bin/tool", "tool"),
    ("/Users/ay/My Secret Project/run", "/Users/ay/My Secret Project/run", "run"),
    ("python3 /Users/ay/x.py /Users/ay/Layoffs Plan.app/Contents/Resources/a", "/usr/bin/python3", "python3"),
    ("/usr/bin/open -a /Users/ay/Private Diary.app/Contents/MacOS/d", "/usr/bin/open", "open"),
    ("node server.js --db /Users/ay/Tax2026.app/Contents/x", "/opt/homebrew/bin/node", "node"),
    ("postgres: ayman payroll_db [local] idle", "/opt/homebrew/bin/postgres", "postgres"),
    ("/Library/Application Support/Vendor/agent", "/Library/Application Support/Vendor/agent", "agent"),
    ("Quarterly-Numbers-for-Board --go", "", "other"),  # a rewritten title and no readable executable: show nothing of it
]  # fmt: skip


@pytest.mark.parametrize(("args", "exe", "shown"), LEAKS)
def test_no_path_or_argument_text_ever_names_a_process(monkeypatch, args, exe, shown):
    monkeypatch.setattr(h, "exe_of", lambda _pid: exe, raising=False)
    monkeypatch.setattr(h, "footprint_of", lambda _pid: None)
    run = lambda argv: f"  7  4000 {args}\n" if argv[0].endswith("/ps") else ""  # noqa: E731
    assert [t["name"] for t in h.Collector(run=run).collect()["top"]] == [shown]


# ----- CONNECTOR-RENAME: the core LaunchAgents the report says are down
LAUNCHCTL = "PID\tStatus\tLabel\n74992\t143\tcom.agent-infra.team-supervisor\n-\t0\tcom.agent-infra.librarian\n10765\t0\tcom.agent-infra.neo4j\n53061\t0\tcom.agent-infra.hub-node\n"


def test_services_down_is_loaded_and_running_not_just_loaded():
    got = h.parse_launchctl_list(LAUNCHCTL)
    assert (
        got["com.agent-infra.neo4j"] is True and got["com.agent-infra.librarian"] is False
    )  # '-' = loaded, not running
    down = h.services_down("mini", got)
    assert down == [
        "hub",
        "brain-mcp",
        "brain-indexer",
        "librarian",
        "tailscaled",
    ]  # not listed at all = down too
    assert h.services_down("macbook", got) == []  # hub-node and the supervisor run
    assert h.services_down("elsewhere", got) is None and h.services_down("mini", {}) is None


def test_the_hub_keeps_exactly_the_names_the_supervisor_can_report():
    from hub.machines import service

    names = {n for core in h.CORE_SERVICES.values() for n, _ in core}
    assert names == set(service.CORE_NAMES)
    assert service.clean({"services": {"down": ["neo4j", "rm -rf", 5, "hub"]}})["services"] == {
        "down": ["hub", "neo4j"]
    }
    assert service.clean({"services": {"down": []}})["services"] == {"down": []}
    assert "services" not in service.clean({"services": "x"})
