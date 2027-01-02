"""RESOURCE-MANAGER step 1: readings that fail stay unknown, owners are proven or "unknown", nothing of anybody's is offered for
closing without a proof, and the level never calms down on missing readings."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from hub_teams import history
from hub_teams.guard import Groups
from hub_teams.resources import __main__ as program
from hub_teams.resources import judge, owners, readings, store
from hub_teams.supervisor import TeamSupervisor

GIB = 1024**3
EDGE = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
HELPER = "/Applications/Microsoft Edge.app/Contents/Frameworks/x/Helpers/Edge Helper.app/Contents/MacOS/Edge Helper"


def proc(pid: int, ppid: int, path: str, args: str = "", **kw: Any) -> owners.Proc:
    got = {"pgid": pid, "age_s": 7200.0, "cpu_s": 1.0, "bytes": GIB} | kw
    return owners.Proc(pid, ppid, command=f"{path} {args}".strip(), exe=path, **got)


def facts(**kw: Any) -> owners.Facts:
    got: dict[str, Any] = {"cwd": lambda pid: "", "responsible": lambda pid: pid} | kw
    return owners.Facts(**got)


def reading(at: float, **kw: Any) -> readings.Reading:
    got = {
        "pressure": 1,
        "mem_total": 16 * GIB,
        "disk_free": 100 * GIB,
        "disk_total": 200 * GIB,
        "load": 2.0,
        "cores": 12,
    } | kw
    return readings.Reading(at, **got)


def test_the_first_proof_wins_and_a_daemon_is_not_its_starters():
    procs = [
        proc(10, 1, "/opt/bin/claude"),
        proc(11, 10, "/bin/zsh"),  # Apple's: hides its environment, so its parent speaks for it
        proc(12, 1, "/opt/homebrew/bin/limactl", "hostagent"),
        proc(13, 1, "/usr/libexec/thing"),
        proc(14, 1, "/opt/tools/server"),
        proc(15, 1, "/opt/tools/worker"),
        proc(16, 1, "/opt/tools/hub"),
        proc(17, 16, "/opt/tools/child"),
    ]
    who = owners.resolve(
        procs,
        facts(
            tags={10: "eng1", 12: "lead"},
            records={16: owners.Who("hub", "system", "launchd")},
            homes={"/w/team": "team-a"},
            cwd=lambda pid: "/w/team/sub" if pid == 15 else "/",
        ),
        time.time(),
    )
    got = {pid: (w.owner, w.found_by) for pid, w in who.items()}
    assert got == {10: ("eng1", "tag"), 11: ("eng1", "parent"), 12: ("Docker", "program"), 13: ("macOS", "path"),
                   14: ("unknown", "nothing"), 15: ("team-a", "folder"), 16: ("hub", "launchd"), 17: ("hub", "parent")}  # fmt: skip


def test_an_apps_helpers_belong_to_the_app_even_when_a_remembered_group_says_otherwise():
    groups, now = Groups(), time.time()
    groups.see(20, "lead", now - 100)
    groups.see(20, "lead", now)
    procs = [
        proc(20, 1, EDGE, age_s=5000.0),
        proc(21, 20, HELPER, "--type=renderer", pgid=20, age_s=60.0),
    ]
    who = owners.resolve(procs, facts(groups=groups), now)
    assert {w.owner for w in who.values()} == {"Microsoft Edge"}
    # the same browser with a profile of its own, started by a member: theirs, helpers too
    test = [
        proc(30, 1, EDGE, "--user-data-dir=/tmp/x/p"),
        proc(31, 30, HELPER, "--type=renderer", pgid=30),
    ]
    assert {w.owner for w in owners.resolve(test, facts(tags={30: "eng2"}), now).values()} == {
        "eng2"
    }


def test_only_proven_orphans_are_leftovers_and_only_a_headless_or_plain_one_would_be_closed():
    procs = [
        proc(40, 1, EDGE),  # Ayman's own browser: no profile given
        proc(41, 1, "/Applications/Ghostty.app/Contents/MacOS/ghostty"),
        proc(
            42,
            1,
            EDGE,
            "--user-data-dir=/Users/x/drive-try --remote-debugging-port=9",
            bytes=2 * GIB,
        ),
        proc(43, 1, EDGE, "--headless --user-data-dir=/tmp/run/p", age_s=20000.0),
        proc(44, 1, "/opt/tools/devserver"),
        proc(45, 1, "/opt/tools/unproven"),
        proc(46, 1, "/opt/tools/young", age_s=30.0),
        proc(47, 1, "/opt/homebrew/bin/limactl", "hostagent"),
    ]
    tags = {41: "lead", 44: "eng1", 46: "eng1", 47: "lead"}
    who = owners.resolve(procs, facts(tags=tags), time.time())
    left = owners.leftovers(procs, who, {}, time.time())
    assert [(x["id"].split("+")[0], x["would"], x["owner"]) for x in left] == [
        ("42", "list", "unknown"),
        ("43", "close", "unknown"),
        ("44", "close", "eng1"),
    ]
    assert not any("/" in x["what"] for x in left)  # no command line, no path


def test_no_word_of_a_command_line_is_ever_written_as_a_name():
    secret = "hunter2"
    procs = [owners.Proc(50, 1, 50, 7200.0, 1.0, f"node /x/server.js {secret}", "", 2 * GIB),
             owners.Proc(51, 1, 51, 7200.0, 1.0, f"/x/{secret}.app/Contents/MacOS/run {secret}", "", GIB)]  # fmt: skip
    who = owners.resolve(procs, facts(tags={50: "eng1"}), time.time())
    written = [owners.table(procs, who, {}), owners.leftovers(procs, who, {}, time.time())]
    assert secret not in json.dumps(written) and "unknown program" in json.dumps(written)


def test_cutting_what_was_done_drops_the_oldest_first():
    did = [{"at": str(i), "what": "x" * 80, "freed": 0} for i in range(300)]
    got = json.loads(store.dump({"v": 1, "did": did}))["did"]
    assert got[-1]["at"] == "299" and len(got) < 300


def test_the_table_sums_by_owner_and_folds_the_small_ones(monkeypatch):
    monkeypatch.setattr(owners, "SHOWN", 3)
    procs = [
        proc(1000 + i, 1, f"/Applications/App{i}.app/Contents/MacOS/x", bytes=(10 - i) * GIB)
        for i in range(5)
    ]
    procs.append(proc(2000, 1, "/opt/tools/odd", bytes=1))
    rows = owners.table(procs, owners.resolve(procs, facts(), 0.0), {})
    assert [(r["owner"], r["bytes"] // GIB) for r in rows] == [
        ("App0", 10),
        ("unknown", 0),
        ("others", 30),
    ]


def test_idle_counts_from_the_last_look_that_used_cpu():
    idle = owners.Idle()
    who = {1: owners.Who("a", "agent", "tag")}
    assert idle.update(0.0, [proc(1, 0, "/x", cpu_s=5.0)], who) == {}
    assert idle.update(60.0, [proc(1, 0, "/x", cpu_s=5.1)], who) == {"a": 60}
    assert idle.update(120.0, [proc(1, 0, "/x", cpu_s=9.0)], who) == {"a": 0}
    assert idle.update(180.0, [proc(1, 0, "/x", cpu_s=9.0)], who) == {"a": 60}


def test_the_level_goes_up_at_once_and_down_after_five_calm_minutes():
    level = judge.Level()
    assert level.step(reading(0))["name"] == "calm"
    assert level.step(reading(10, disk_free=12 * GIB)) == {
        "name": "tight",
        "since": 10,
        "why": "12 GB of disk is free (under 15)",
    }
    assert level.step(reading(20, disk_free=8 * GIB))["name"] == "danger"
    assert level.step(reading(30))["name"] == "danger"
    assert (
        level.step(reading(200, disk_free=20 * GIB))["name"] == "danger"
    )  # not calm, but lower: the clock runs
    assert level.step(reading(331))["name"] == "busy"  # the worst of the lower ones seen meanwhile
    assert level.step(reading(340))["name"] == "busy"
    assert level.step(reading(700))["name"] == "calm"


def test_warn_pressure_counts_only_when_it_lasts_and_critical_at_once():
    level = judge.Level()
    assert level.step(reading(0, pressure=2))["name"] == "calm"
    assert level.step(reading(599, pressure=2))["name"] == "calm"
    assert level.step(reading(600, pressure=2))["name"] == "busy"
    assert level.step(reading(610, pressure=4))["name"] == "danger"


def test_swap_and_compressed_memory_that_stay_over_their_line_are_tight():
    for over in ({"swap_used": int(7.2 * GIB)}, {"compressor": 7 * GIB}):
        level = judge.Level()
        assert level.step(reading(0, **over))["name"] == "calm"
        assert level.step(reading(890, **over))["name"] == "calm"
        got = level.step(reading(900, **over))
        assert got["name"] == "tight" and got["why"].startswith("for 15 minutes now: ")
        fine = dict.fromkeys(over, 4 * GIB)
        level.step(reading(910, **fine))
        assert level.step(reading(1300, **fine))["name"] == "calm"
        assert level.step(reading(1310, **over))["name"] == "calm"  # the time starts anew
    level = judge.Level()
    level.step(reading(0, swap_used=8 * GIB))
    level.step(reading(500, swap_used=None))  # one that failed does not end it
    assert level.step(reading(900, swap_used=8 * GIB))["name"] == "tight"


def test_dockers_machine_counts_as_tight_and_never_as_this_macs_danger():
    level = judge.Level()
    assert level.step(reading(0), None, 600 * 1024**2)["name"] == "calm"
    got = level.step(reading(10), None, 40 * 1024**2)
    assert got["name"] == "tight" and "Docker's machine has 40 MB free" in got["why"]
    assert level.step(reading(20, disk_free=8 * GIB), None, 40 * 1024**2)["name"] == "danger"


def test_a_missing_reading_is_never_calm():
    level = judge.Level()
    assert level.step(reading(0, disk_free=None)) == {
        "name": "unknown",
        "since": None,
        "why": "disk not known",
    }
    assert level.step(reading(10, disk_free=12 * GIB))["name"] == "tight"
    for at in (20, 400, 900):
        got = level.step(reading(at, disk_free=None))
        assert got["name"] == "tight" and got["why"].endswith("(disk not known)")
    rows = judge.resources(readings.Reading(0), None, {}, {"out_in_s": None, "text": "no forecast"}, {"out_in_s": None, "text": "no forecast"})  # fmt: skip
    assert [
        r["key"] for r in rows
    ] == "memory disk cpu gpu procs files network heat screen docker plan".split()
    assert all(
        r["used_pct"] is None and r["free"] is None and r["text"] == "not known" for r in rows
    )


def test_a_forecast_is_given_only_when_the_line_fits():
    falling = [(i * 60.0, (100 - i) * GIB) for i in range(20)]
    got = judge.forecast(falling, falling_runs_out=True)
    assert got["out_in_s"] == 81 * 60 and got["text"].startswith("full in")
    assert judge.forecast(falling[:9], True)["text"] == "no forecast"
    assert judge.forecast([(i * 60.0, 50 * GIB) for i in range(20)], True) == {
        "out_in_s": None,
        "text": "steady",
    }
    jumps = [(i * 60.0, (100 if i % 2 else 60) * GIB) for i in range(20)]
    assert judge.forecast(jumps, True)["text"] == "no forecast"


def test_a_reading_with_nothing_to_read_is_all_unknown():
    def broken() -> Any:
        raise OSError

    r = readings.read(5.0, run=lambda args: "", disk=broken, load=broken, procs=lambda: None)
    assert r == readings.Reading(5.0)


def test_the_program_writes_the_file_and_one_history_line_a_minute(tmp_path):
    clock = [datetime(2027, 1, 1, tzinfo=UTC).timestamp()]
    watch = program.Watch(tmp_path, "mini", run=lambda args: "", read=lambda at: reading(at), clock=lambda: clock[0], home=tmp_path)  # fmt: skip
    watch.run_for(130, sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    doc = store.load(tmp_path)
    assert (
        doc
        and doc["v"] == 1
        and doc["mode"] == "practice"
        and doc["level"]["name"] == "calm"
        and doc["did"] == []
    )
    assert store.fresh(tmp_path, clock[0]) and not store.fresh(tmp_path, clock[0] + 600)
    lines = (tmp_path / history.FILE).read_text().splitlines()
    assert len(lines) == 3 and json.loads(lines[-1])["level"] == "calm"


def test_cutting_owners_keeps_the_others_row_and_the_sum():
    rows = [{"owner": "x" * 40, "kind": "agent", "bytes": 2, "procs": 1}] * 300
    others = {"owner": "others", "kind": "other", "bytes": 5, "procs": 5}
    got = json.loads(store.dump({"v": 1, "owners": [*rows, others]}))["owners"]
    assert (
        got[-1]["owner"] == "others"
        and sum(r["bytes"] for r in got) == 605
        and sum(r["procs"] for r in got) == 305
    )


def test_the_file_is_cut_to_fit_the_health_report_and_two_copies_never_write(tmp_path):
    doc = {
        "v": 1,
        "at": "2027-01-01T00:00:00Z",
        "owners": [{"owner": "x" * 40, "bytes": 1}] * 500,
        "leftovers": [],
        "did": [],
    }
    store.write(tmp_path, doc)
    assert len((tmp_path / store.FILE).read_text()) <= store.MAX_BYTES and store.load(tmp_path)
    with store.only_one(tmp_path) as first:
        with store.only_one(tmp_path) as second:
            assert first and not second


def test_the_supervisor_samples_only_when_the_program_does_not_and_sends_its_file_along(tmp_path):
    now = datetime(2027, 1, 1, tzinfo=UTC).timestamp()
    sup: Any = TeamSupervisor.__new__(TeamSupervisor)
    sup.reg = SimpleNamespace(base=tmp_path)
    sup.host, sup.clock = "mini", lambda: now
    sup.api = SimpleNamespace(send_dm=lambda *a: None)
    sup.log = lambda *a, **kw: None
    assert sup.resource_metrics() == {}
    store.write(tmp_path, {"v": 1, "at": "2027-01-01T00:00:00Z"})
    sampled: list[int] = []
    collector: Any = SimpleNamespace(collect=lambda: sampled.append(1) or {}, run=lambda args: "")
    sup.check_memory(collector)
    assert sampled == [] and not (tmp_path / history.FILE).exists()
    assert sup.resource_metrics()["resources"]["v"] == 1
    sup.clock = lambda: now + 3600  # the program stopped: the supervisor samples again
    sup.check_memory(collector)
    assert sampled == [1] and (tmp_path / history.FILE).exists()


def test_the_plan_names_each_account_and_an_old_figure_is_not_known(tmp_path):
    now = 100_000.0
    for name, pct, at, resets in ((".claude", 45, now, now + 9), (".claude-b", 13, now, now + 9), (".claude-old", 99, 1.0, now + 9),
                                  (".claude-reset", 88, now, now - 9)):  # fmt: skip
        (tmp_path / name).mkdir()
        week = {"used_percentage": pct, "resets_at": resets}
        (tmp_path / name / "usage-state.json").write_text(
            json.dumps({"captured_at": at, "rate_limits": {"seven_day": week}})
        )
    (tmp_path / ".claude-empty").mkdir()
    got = program.weeks_used(now, tmp_path)
    assert got == {"main": 45, "claude-b": 13, "claude-old": None, "claude-reset": None}
    flat = {"out_in_s": None, "text": "no forecast"}
    row = judge.resources(readings.Reading(now), None, got, flat, flat)[-1]
    assert (
        row["used_pct"] == 45
        and row["text"] == "week used: main 45%, claude-b 13%; not known: claude-old, claude-reset"
    )
    assert (
        judge.resources(readings.Reading(now), None, {"main": None}, flat, flat)[-1]["text"]
        == "not known"
    )


def test_what_was_done_is_read_back_newest_eight(tmp_path):
    assert store.did(tmp_path) == []
    lines = [
        json.dumps({"at": f"2027-01-01T00:{i:02}:00Z", "what": "x" * 200, "freed": i})
        for i in range(10)
    ]
    (tmp_path / store.DID).write_text("\n".join(lines) + "\n{half")
    got = store.did(tmp_path)
    assert (
        [d["freed"] for d in got] == list(range(2, 10))
        and len(got[0]["what"]) == 80
        and got[0]["practice"] is True
    )
