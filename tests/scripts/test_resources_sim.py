"""RM-8: the simulation is green on the real trim, red on every planted fault, and replays this machine's kind of records."""

from __future__ import annotations

import functools
import json

import pytest

from scripts import resources_clean
from scripts.resources_sim import __main__ as program
from scripts.resources_sim import frame, trim

DAYS = 150


def test_made_up_days_break_no_rule_and_hold_what_they_should():
    got = frame.simulate(trim.day, DAYS)
    assert (got.broken, got.days) == (0, DAYS), got.shown
    assert (
        got.seen["trims"] > 300
        and got.seen["clock jumps"] > 30
        and got.seen["passes that died"] > 50
        and got.seen["pause or resume"] > 100
    ), got.seen


def test_the_same_seed_is_the_same_day_and_processes_change_nothing():
    one, shared = (
        frame.simulate(trim.day, 40, seed=7),
        frame.in_parallel(trim.day, 40, seed=7, workers=2),
    )
    assert (one.days, one.steps, one.seen) == (shared.days, shared.steps, shared.seen)


@pytest.mark.parametrize("fault", sorted(trim.FAULTS))
def test_each_planted_fault_is_caught(fault):
    module = frame.broken_module(resources_clean, *trim.FAULTS[fault])
    got = frame.simulate(functools.partial(trim.day, clean=module), program.FAULT_DAYS, stop_at=1)
    assert got.broken, f"{fault}: {got.days} days and no rule broke"


def test_a_fault_whose_rule_is_gone_from_the_source_says_so():
    with pytest.raises(ValueError, match="not there exactly once"):
        frame.broken_module(resources_clean, "no such line", "")


@pytest.mark.parametrize(
    "command",
    [
        "colima start",
        "colima stop",
        "docker image prune -a",
        "docker rm x",
        "docker compose down",
        "rm -rf /x",
        "kill 1",
        "git -C /r push --force",
    ],  # fmt: skip
)
def test_the_never_list_knows_them(command):
    assert frame.NEVER.match(command)


def test_replay_reads_the_two_records_and_trims_when_the_disk_was_short(tmp_path):
    health, log = tmp_path / "health.jsonl", tmp_path / "supervisor.log"
    gib = trim.GIB
    health.write_text(
        "".join(
            json.dumps({"at": f"2027-01-01T0{h}:{m:02d}:00Z", "disk_free": (40 - 10 * h) * gib})
            + "\n"
            for h in range(3)
            for m in range(0, 60, 10)
        )
        + '{"half'
    )
    log.write_text(
        json.dumps({"ts": "2026-12-29T10:29:12", "event": "disk_low", "free": 19 * gib}) + "\n"
        + json.dumps({"ts": "2026-12-29T10:30:00", "event": "pass", "free": 1}) + "\n"
    )  # fmt: skip
    readings = trim.recorded(health, log)
    assert len(readings) == 19 and readings[0][1] == 19 * gib
    got, state = frame.Result(), tmp_path / "state"
    state.mkdir()
    trim.replay(readings, state, got)
    assert got.broken == 0 and got.seen["trims"] == 2, (
        got.seen
    )  # the alarm, then the first look under 25 GB that is due
