"""The weekly drill (phase 12): off until switched on, one row at a time, stops for a tight Mini and goes on from there."""

from __future__ import annotations

import json
import sys
import time
from collections import namedtuple
from pathlib import Path

import pytest

from hub_teams import jobs
from scripts.breakit import __main__ as drill
from scripts.breakit import rows_days, table, weekly

ROWS = ["alpha", "beta", "planted-gamma"]


@pytest.fixture
def data(tmp_path, monkeypatch):
    data = tmp_path / "data"
    (data / "run").mkdir(parents=True)
    monkeypatch.setattr(weekly, "tight", lambda _d: "")
    monkeypatch.setattr(weekly, "at_night", lambda _t: True)
    return data


def _on(data: Path) -> None:
    weekly.switch(data).touch()


class Lane:
    """Stands in for the drill lane: writes the row's line as the drill would, or answers with a code."""

    def __init__(self, colours: dict[str, str] | None = None, codes: dict | None = None) -> None:
        self.ran: list[str] = []
        self.colours, self.codes = colours or {}, codes or {}

    def __call__(self, row: str, out: Path, any_time: bool) -> int:
        self.ran.append(row)
        if row in self.codes:
            return self.codes[row]
        out.mkdir(parents=True, exist_ok=True)
        with (out / "rows.jsonl").open("a") as f:
            colour = self.colours.get(row, weekly.expected(row))
            f.write(json.dumps({"key": row, "colour": colour, "run": "x run-000001"}) + "\n")
        return 0


def _go(data: Path, lane: Lane) -> dict:
    assert weekly.go(data, in_lane=lane, rows=lambda: list(ROWS)) == 0
    return weekly.load(data)


def _incidents(data: Path) -> list[str]:
    path = data / "run" / "incidents.jsonl"
    return [json.loads(x)["key"] for x in path.read_text().splitlines()] if path.exists() else []


def test_off_until_switched_on(data):
    lane = Lane()
    assert _go(data, lane) == {}
    assert lane.ran == []
    assert weekly.check(data, time.time()) == ""


def test_a_round_runs_every_row_once_and_a_planted_red_is_as_it_should_be(data):
    _on(data)
    lane = Lane()
    state = _go(data, lane)
    assert lane.ran == ROWS
    assert state["done"] == {"alpha": "green", "beta": "green", "planted-gamma": "red"}
    assert state["finished"] and not state["left"]
    assert _incidents(data) == []
    assert weekly.check(data, time.time()) == ""
    _go(data, lane)
    assert lane.ran == ROWS  # the next round is a week away


def test_a_red_row_and_a_green_planted_one_are_noted(data):
    _on(data)
    _go(data, Lane({"beta": "red", "planted-gamma": "green"}))
    assert _incidents(data) == ["drill:beta", "drill:planted-gamma"]
    assert "beta" in weekly.check(data, time.time())


def test_the_next_round_begins_a_week_after_the_last_began(data):
    _on(data)
    lane = Lane()
    state = _go(data, lane)
    state["started"] -= 7 * 86400
    weekly.save(data, state)
    _go(data, lane)
    assert lane.ran == ROWS * 2


def test_a_tight_mini_stops_the_round_and_the_next_night_goes_on_there(data, monkeypatch):
    _on(data)
    lane = Lane(codes={"beta": weekly.STOPPED})
    state = _go(data, lane)
    assert lane.ran == ["alpha", "beta"] and state["left"] == ["beta", "planted-gamma"]
    assert state["held"] and state["finished"] is None
    later = Lane()
    state = _go(data, later)
    assert later.ran == ["beta", "planted-gamma"] and state["finished"]
    assert _incidents(data) == []


def test_no_row_starts_while_the_mini_is_tight(data, monkeypatch):
    _on(data)
    monkeypatch.setattr(weekly, "tight", lambda _d: "the Mini is short of memory")
    lane = Lane()
    state = _go(data, lane)
    assert lane.ran == [] and state["left"] == ROWS
    assert "short of memory" in weekly.summary(state)


def test_no_row_starts_outside_the_night(data, monkeypatch):
    _on(data)
    monkeypatch.setattr(weekly, "at_night", lambda _t: False)
    lane = Lane()
    assert _go(data, lane)["held"] == "outside the night"
    assert lane.ran == []


def test_a_row_stopped_three_times_or_not_runnable_twice_is_left_out_and_noted(data):
    _on(data)
    for _ in range(weekly.STOPS):
        state = _go(data, Lane(codes={"alpha": weekly.STOPPED}))
    assert state["done"]["alpha"] == "empty" and "alpha" not in state["left"]
    assert _incidents(data) == ["drill:alpha"]
    state["started"] -= 7 * 86400
    state["left"] = []
    weekly.save(data, state)
    lane = Lane(codes={"beta": 1})
    state = _go(data, lane)
    assert lane.ran.count("beta") == weekly.TRIES
    assert state["done"]["beta"] == "empty" and _incidents(data)[-1] == "drill:beta"


def test_switching_off_ends_the_run_after_the_row_under_way(data):
    _on(data)

    class Off(Lane):
        def __call__(self, row, out, any_time):
            weekly.switch(data).unlink()
            return super().__call__(row, out, any_time)

    lane = Off()
    assert _go(data, lane)["left"] == ROWS[1:] and lane.ran == ["alpha"]


def test_a_drill_that_gives_no_result_at_all_ends_the_night(data):
    _on(data)
    lane = Lane(codes={"alpha": 1, "beta": 1, "planted-gamma": 1})
    state = _go(data, lane)
    assert lane.ran == ["alpha", "alpha", "beta"] and "no result" in state["held"]
    assert state["left"] == ["beta", "planted-gamma"]


def test_a_round_that_stands_still_fails_the_self_test(data, monkeypatch):
    _on(data)
    state = _go(data, Lane(codes={"beta": weekly.STOPPED}))
    assert weekly.check(data, time.time()) == ""
    assert "three nights" in weekly.check(data, state["last"] + 4 * 86400)


def test_tight_names_memory_disk_releases_and_full_checks(tmp_path, monkeypatch):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setenv("AGENT_JOBS_DIR", str(tmp_path / "jobs"))
    pressure = tmp_path / "pressure"
    pressure.write_text("1")
    monkeypatch.setenv("AGENT_JOBS_PRESSURE_FILE", str(pressure))
    monkeypatch.setattr(weekly.shutil, "disk_usage", lambda _p: usage(0, 0, 50e9))
    held: dict[str, dict] = {}
    monkeypatch.setattr(weekly.jobs, "holder", lambda slot: held.get(slot, {}))
    assert weekly.tight(tmp_path) == ""
    held["heavy"] = {"what": "engineer: unit tests of the parser"}
    assert weekly.tight(tmp_path) == ""
    held["heavy"] = {"what": "another team: release rehearsal", "cmd": "make checkpoint"}
    assert weekly.tight(tmp_path) == ""
    held["heavy"] = {"what": "?", "cmd": "bash -c 'cd x && make check'"}
    assert "full check" in weekly.tight(tmp_path)
    held["heavy"] = {"what": "release 14: full check"}
    assert "full check" in weekly.tight(tmp_path)
    held["heavy"] = {"what": "?", "turn": "k", "sha": "abcdef1234"}  # the commit being shipped
    (tmp_path / "jobs").mkdir(exist_ok=True)
    turn = {"holder": {"sha": "abcdef1234", "until": time.time() + 600}}
    (tmp_path / "jobs" / "turn-k.json").write_text(json.dumps(turn))
    assert "full check" in weekly.tight(tmp_path)
    held["heavy"] = {"what": "?", "card": "C1"}  # a lead's mark
    assert weekly.tight(tmp_path) == ""
    monkeypatch.setattr(weekly.jobs, "_marked", lambda e, _line: e.get("card") == "C1")
    assert "full check" in weekly.tight(tmp_path)
    held.clear()
    held["deploy"] = {"what": "prod deploy"}
    assert "release" in weekly.tight(tmp_path)
    held.clear()
    monkeypatch.setattr(weekly.shutil, "disk_usage", lambda _p: usage(0, 0, 19e9))
    assert "20 GB" in weekly.tight(tmp_path)
    pressure.write_text("2")
    assert "memory" in weekly.tight(tmp_path)


CHILD = """
import pathlib, sys, time
mark = pathlib.Path(sys.argv[1])
try:
    mark.with_suffix(".up").touch()
    time.sleep(60)
except KeyboardInterrupt:
    mark.touch()
"""


def test_a_row_under_way_is_interrupted_when_the_mini_gets_tight(data, tmp_path, monkeypatch):
    mark = tmp_path / "taken-down"
    monkeypatch.setattr(weekly, "LOOK_S", 0.1)
    monkeypatch.setattr(weekly, "END_S", 20.0)
    up = mark.with_suffix(".up")
    monkeypatch.setattr(weekly, "tight", lambda _d: "short of memory" if up.exists() else "")
    argv = [sys.executable, "-c", CHILD, str(mark)]
    t0 = time.monotonic()
    assert weekly.one("alpha", tmp_path / "out", data, False, argv) == weekly.STOPPED
    assert mark.exists() and time.monotonic() - t0 < 30  # its own `finally` had its turn


def test_a_long_row_opens_the_round_and_has_its_own_limit(data, tmp_path, monkeypatch):
    monkeypatch.setattr(weekly, "LONG_ROWS", {"beta": 30.0})
    _on(data)
    lane = Lane()
    _go(data, lane)
    assert lane.ran == ["beta", "alpha", "planted-gamma"]
    monkeypatch.setattr(weekly, "LOOK_S", 0.1)
    monkeypatch.setattr(weekly, "ROW_LIMIT_S", 0.3)
    argv = [sys.executable, "-c", "import time; time.sleep(1.5)"]
    assert weekly.one("beta", tmp_path / "out", data, False, argv) == 0
    assert weekly.one("alpha", tmp_path / "out", data, False, argv) == weekly.STOPPED


def test_the_row_with_google_away_fits_in_its_limit_and_in_the_drill_lane():
    longest = rows_days.AWAY_S + 2 * rows_days.SETTLE_S + rows_days.FROZEN_LIMIT_S
    limit = weekly.LONG_ROWS["day-google-away"]
    assert longest + 600 < limit  # the copy coming up and being whole
    assert limit + weekly.END_S < jobs.LIMIT_S["drill"]
    assert set(weekly.LONG_ROWS) <= set(weekly.all_rows())


def test_one_looks_again_before_it_starts(data, tmp_path, monkeypatch):
    monkeypatch.setattr(weekly, "tight", lambda _d: "a release is being put on")
    argv = [sys.executable, "-c", "raise SystemExit('must not run')"]
    assert weekly.one("alpha", tmp_path / "out", data, False, argv) == weekly.NOT_NOW


@pytest.mark.parametrize(
    ("colours", "args", "reused", "kept"),
    [
        (("green", "red"), [], False, False),
        (("red", "red"), [], False, True),  # a row that went wrong keeps its logs
        (("green", "green"), [], False, True),  # a planted one that did not turn red
        (("green", "red"), ["--keep"], False, True),
        (("green", "red"), [], True, True),  # the folder was there before this run
    ],
)
def test_a_run_as_it_should_be_removes_its_own_folder(
    tmp_path, monkeypatch, colours, args, reused, kept
):
    root = tmp_path / "run-000001"
    (root / "logs").mkdir(parents=True)

    class Fake:
        def __init__(self):
            self.root, self.reused = root, reused

        def prepare(self):
            pass

        def close(self):
            return []

    def row_of(colour):
        return ("keeper", "x", lambda _c, r: setattr(r, "colour", colour))

    fakes = {"alpha": row_of(colours[0]), "planted-gamma": row_of(colours[1])}
    monkeypatch.setattr(drill.copy, "Copy", Fake)
    monkeypatch.setattr(drill.rows, "ROWS", fakes)
    monkeypatch.setattr(drill.rows, "settle", lambda _c: None)
    assert drill.main([*fakes, "--out", str(tmp_path / "out"), *args]) == 0
    assert root.exists() is kept


def test_the_round_takes_every_row_the_drill_knows():
    rows = weekly.all_rows()
    assert len(rows) > 30 and len(rows) == len(set(rows))


def test_the_table_files_the_doorbell_rows_under_the_wakes():
    row = {"key": "wake-target-stale", "mechanic": "doorbell", "broken": "b", "detected": "d",
           "recovered": "r", "note": "", "says": "s", "colour": "green", "run": "now"}  # fmt: skip
    text = table.render({row["key"]: row})
    assert "| wakes / doorbells | b |" in text
    assert "wakes / doorbells | not run yet" not in text
