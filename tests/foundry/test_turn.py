"""The turn to ship (foundry/ship/turn.py): one ship at a time, a line, and nothing stuck."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SHIP = Path(__file__).resolve().parents[2] / "foundry" / "ship"
sys.path.insert(0, str(SHIP))
import turn  # noqa: E402

CARD = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
SHA = "a" * 40


class Clock:
    now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()
    monkeypatch.setattr(turn, "clock", c)
    monkeypatch.setenv(turn.SESSION_PID, str(os.getpid()))  # "my session" is this test
    return c


@pytest.fixture
def told(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    got: list[str] = []
    monkeypatch.setattr(turn, "_send", lambda to, text: got.append(to))
    return got


@pytest.fixture
def repo(tmp_path: Path) -> str:
    subprocess.run(["git", "init", "-q", str(tmp_path / "r")], check=True)
    return str(tmp_path / "r")


def ship(repo: str, who: str, **more: Any) -> dict[str, Any]:
    return turn.take(repo, who, CARD, SHA, "ship", **more)


def hold(repo: str, who: str, **more: Any) -> dict[str, Any]:
    return turn.take(repo, who, CARD, SHA, "hold", "full check", **more)


def test_two_at_once_and_the_line_keeps_its_order(repo: str, clock: Clock, told: list[str]) -> None:
    first = ship(repo, "lead")
    with pytest.raises(turn.Busy, match="place 1: lead is shipping"):
        ship(repo, "lead-2")
    with pytest.raises(turn.Busy, match="place 2"):
        ship(repo, "eng")
    with pytest.raises(turn.Busy, match="place 1"):  # asking again keeps the place
        ship(repo, "lead-2")
    with pytest.raises(
        turn.Busy
    ):  # the same agent in a second shell does not get a running ship's turn
        ship(repo, "lead")
    assert told == []
    turn.done(repo, first)
    assert told == ["lead-2"]  # once, the first in line only
    turn.tell_first(repo, "someone")
    assert told == ["lead-2"]
    with pytest.raises(turn.Busy):  # free, but kept for the first
        ship(repo, "eng")
    turn.done(repo, ship(repo, "lead-2"))
    assert told == ["lead-2", "eng"]


def test_a_free_turn_is_not_kept_for_ever(repo: str, clock: Clock, told: list[str]) -> None:
    first = ship(repo, "lead")
    with pytest.raises(turn.Busy):
        ship(repo, "gone-quiet")
    turn.done(repo, first)
    clock.now += turn.KEPT_S + 1
    turn.done(repo, ship(repo, "eng"))
    assert turn.peek(repo)["line"] == []


HOLDER = """
import sys, time
sys.path.insert(0, sys.argv[1])
import turn
turn.take(sys.argv[2], "lead", sys.argv[3], sys.argv[4], "ship")
print("held", flush=True)
time.sleep(60)
"""


def test_a_ship_that_is_killed_loses_the_turn(repo: str, clock: Clock, told: list[str]) -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(SHIP), repo, CARD, SHA],
        stdout=subprocess.PIPE, text=True, env={**os.environ, "PYTHONPATH": str(SHIP.parents[1])},
    )  # fmt: skip
    try:
        assert child.stdout and child.stdout.readline().strip() == "held"
        with pytest.raises(turn.Busy):
            ship(repo, "eng")
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()
    assert turn.wait(repo, "eng", every=0.01) == "it is your turn: run your ship"
    turn.done(repo, ship(repo, "eng"))


def test_a_hold_runs_out_renews_and_ends_with_its_session(
    repo: str, clock: Clock, told: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    hold(repo, "lead", minutes=999)  # never more than an hour
    clock.now += turn.HOLD_S - 60
    with pytest.raises(turn.Busy, match="runs out in 1 min"):
        ship(repo, "eng")
    hold(repo, "lead")  # renewed
    clock.now += turn.HOLD_S - 60
    assert turn.peek(repo)["holder"]["who"] == "lead"
    clock.now += 61
    assert turn.peek(repo)["holder"] is None

    other = subprocess.Popen(["sleep", "60"])
    try:
        monkeypatch.setenv(turn.SESSION_PID, str(other.pid))
        turn.give(repo, "eng")
        hold(repo, "lead")
        assert turn.peek(repo)["holder"]
    finally:
        other.kill()
        other.wait()
    assert turn.peek(repo)["holder"] is None


def test_own_hold_becomes_the_ship_and_comes_back_when_nothing_was_merged(
    repo: str, clock: Clock
) -> None:
    hold(repo, "lead")
    got = ship(repo, "lead")
    turn.done(repo, got, restore=True)
    assert turn.peek(repo)["holder"]["kind"] == "hold"
    turn.done(repo, ship(repo, "lead"))
    assert turn.peek(repo)["holder"] is None


def test_take_over_takes_a_hold_or_the_line_and_writes_why(
    repo: str, clock: Clock, told: list[str]
) -> None:
    hold(repo, "lead")
    new = ship(repo, "lead-2", take_over="lead left for the night")
    log = [json.loads(x) for x in (turn.jobs.state_dir() / "turn.log").read_text().splitlines()]
    assert any(x["what"] == "taken over" and x["was"] == "lead" and "left" in x["why"] for x in log)
    with pytest.raises(turn.Busy):
        ship(repo, "eng")
    turn.done(repo, new)  # free, and eng is first in line
    turn.done(repo, ship(repo, "lead", take_over="eng is not coming back"))


def test_a_running_ship_is_never_taken_over(repo: str, clock: Clock) -> None:
    running = ship(repo, "lead")
    for attempt in (ship, hold):
        with pytest.raises(
            turn.Busy, match=f"not taken over: lead's ship is running .pid {os.getpid()}, for 0 min"
        ):
            attempt(repo, "lead-2", take_over="I am in a hurry")
    assert turn.peek(repo)["holder"]["who"] == "lead"
    turn.done(repo, running)


def test_a_message_that_did_not_go_is_tried_again_and_stops_nothing(
    repo: str, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(to: str, text: str) -> None:
        raise OSError("hub down")

    monkeypatch.setattr(turn, "_send", down)
    first = ship(repo, "lead")
    with pytest.raises(turn.Busy):
        ship(repo, "eng")
    turn.done(repo, first)
    sent: list[str] = []
    turn.tell_first(repo, "lead", send=lambda to, text: sent.append(to))
    assert sent == ["eng"]


def test_another_repository_has_its_own_turn(repo: str, tmp_path: Path, clock: Clock) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path / "other")], check=True)
    a = ship(repo, "lead")
    b = ship(str(tmp_path / "other"), "tenure-lead")
    turn.done(repo, a)
    turn.done(str(tmp_path / "other"), b)


def test_a_broken_state_file_holds_nobody_up(repo: str, clock: Clock) -> None:
    turn.done(repo, ship(repo, "lead"))
    next(turn.jobs.state_dir().glob("turn-*.json")).write_text("{not json")
    turn.done(repo, ship(repo, "eng"))
