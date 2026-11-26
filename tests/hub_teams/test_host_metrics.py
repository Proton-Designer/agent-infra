"""TASK-203: the collector's parsers on captured macOS text, process naming (never args), and that reporting never hurts the supervisor."""

from __future__ import annotations

from hub_teams import host_metrics as h
from tests.hub_teams.fakes import FakeHub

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


def test_process_names_never_carry_arguments_or_paths():
    n = h.process_name
    assert n(
        "/Users/x/dev/jarvis/l1_wakeword/.venv/bin/python /Users/x/dev/jarvis/l1_wakeword/daemon.py --live-deliver"
    ) == ("Jarvis listener", False)
    assert n("/opt/homebrew/bin/whisper-server -m model.bin --port 8811") == (
        "whisper-server",
        False,
    )
    assert n("/usr/bin/java -cp neo4j-server.jar org.neo4j.server") == ("Neo4j", False)
    assert n("claude --resume abc --model opus") == ("Claude Code", True)
    assert n("/Users/x/.local/share/claude/versions/3.1/claude --x") == ("Claude Code", True)
    assert n(
        "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge --headless --user-data-dir=/secret"
    ) == ("Microsoft Edge", False)
    assert n("/usr/bin/python3 /home/x/secret-script.py --token abc") == ("python3", False)
    for args in ("/x/y/tool --password hunter2", "node /Users/me/private/server.js --key=1"):
        name = n(args)[0]
        assert (
            "/" not in name and "--" not in name and "hunter2" not in name and "private" not in name
        )


def test_top_sums_claude_sessions_and_uses_footprint():
    rows = [
        (1, 100, "claude --resume a"),
        (2, 200, "claude"),
        (3, 500, "/x/whisper-server"),
        (4, 50, "/bin/zsh"),
        (5, 400, "/Applications/Foo.app/Contents/MacOS/Foo"),
    ]
    top = h.top_processes(rows, lambda pid: {3: 900}.get(pid))
    assert top == [
        {"name": "whisper-server", "bytes": 900},
        {"name": "Foo", "bytes": 400},
        {"name": "2 Claude Code sessions", "bytes": 300},
    ]


def test_collect_survives_every_command_failing_and_is_complete_with_captured_text():
    out = h.Collector(run=lambda _args: "", clock=lambda: 5000.0).collect()
    assert "memory" not in out and "chip" not in out and "top" not in out
    answers = {"machdep.cpu.brand_string": "Apple M6", "hw.ncpu": "12", "hw.memsize": "17179869184", "kern.boottime": "{ sec = 1000, usec = 0 }",
               "vm.swapusage": "total = 3072.00M  used = 1.00M  free = 1.00M", "kern.memorystatus_vm_pressure_level": "2"}  # fmt: skip

    def run(args):
        if args[0].endswith("sysctl"):
            return answers.get(args[-1], "")
        return {"vm_stat": VM, "sw_vers": "27.2.1\n", "memory_pressure": "System-wide memory free percentage: 40%", "pmset": "Now drawing from 'AC Power'",
                "ps": "  10  2000 claude --x\n  11  3000 /x/whisper-server\n"}[args[0].rsplit("/", 1)[-1]]  # fmt: skip

    out = h.Collector(run=run, clock=lambda: 5000.0).collect()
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

    class Col:
        def collect(self):
            return {"cores": 1}

    assert sup.report_machine(Col()) is True and hub.machines == [("mini", {"cores": 1})]  # type: ignore[arg-type]

    class Broken:
        def collect(self):
            raise OSError("boom")

    assert sup.report_machine(Broken()) is False and logged  # type: ignore[arg-type]
