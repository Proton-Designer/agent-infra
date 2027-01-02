"""RM-8: the simulation is green on the real job line, red on every planted fault, and replays this machine's kind of records."""

from __future__ import annotations

import functools
import json
import os

import pytest

from hub_teams import jobs
from scripts.resources_sim import frame, line


def test_the_same_seed_is_the_same_day_and_processes_change_nothing():
    one, shared = (
        frame.simulate(line.day, 10, seed=7),
        frame.in_parallel(line.day, 10, seed=7, workers=2),
    )
    assert (one.days, one.steps, one.seen) == (shared.days, shared.steps, shared.seen)


def test_a_fault_whose_rule_is_gone_from_the_source_says_so():
    with pytest.raises(ValueError, match="not there exactly once"):
        frame.broken_module(jobs, "no such line", "")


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


def test_the_order_by_card_keeps_the_approved_rules_over_made_up_days():
    got = frame.simulate(line.day, 40)
    assert got.broken == 0 and got.seen["jobs"] > 2000, got.shown


@pytest.mark.parametrize("fault", sorted(line.FAULTS))
def test_each_planted_fault_of_the_order_is_caught(fault):
    module = frame.broken_module(jobs, *line.FAULTS[fault])
    got = frame.simulate(functools.partial(line.day, module=module), 200, stop_at=1)
    assert got.broken, f"{fault}: {got.days} days and no rule broke"


def test_the_recorded_jobs_are_replayed_under_both_orders_and_the_folder_setting_is_put_back(
    tmp_path, monkeypatch
):
    waits = tmp_path / "waits.jsonl"

    def row(who: str, at: float, runs: float, **more: str) -> str:
        return json.dumps(
            {
                "who": who,
                "lane": "test",
                "queued": at,
                "started": at + 5,
                "ended": at + 5 + runs,
                **more,
            }
        )

    waits.write_text(
        "\n".join(
            [
                row("a-engineer-1", 100.0, 60),
                row("a-engineer-2", 101.0, 700),
                row("b-lead-1", 102.0, 30),
                row("b-lead-1", 102.0, 30, waiting="in line"),
                row("lead", 103.0, 5),
                json.dumps({"who": "x", "lane": "deploy"}),
                "{half",
            ]
        )  # fmt: skip
    )
    played = line.recorded(waits)
    assert [(j.who, j.team, j.long) for j in played] == [
        ("a-engineer-1", "a", False), ("a-engineer-2", "a", True), ("b-lead-1", "b", False), ("lead", "agent-hub", False)]  # fmt: skip
    real_clock = jobs.clock
    monkeypatch.setenv("AGENT_JOBS_DIR", "/somewhere/else")
    state = tmp_path / "state"
    state.mkdir()
    rows, got = line.side_by_side(played, state, slots=1)
    assert got.broken == 0 and got.steps == 4 and rows[-1].startswith("all")
    assert os.environ["AGENT_JOBS_DIR"] == "/somewhere/else"
    assert jobs.clock is real_clock
