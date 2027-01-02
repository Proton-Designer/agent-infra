"""TEAM-CONTROLS: between two ticks the supervisor keeps looking for the owner's Start/Stop, about once a second."""

from __future__ import annotations

from typing import Any

from hub_teams.api import ApiError
from hub_teams.supervisor import TeamSupervisor


class Clock:
    def __init__(self) -> None:
        self.now, self.slept = 0.0, []

    def sleep(self, s: float) -> None:
        self.slept.append(s)
        self.now += s


def supervisor(handle: Any, said: list[str]) -> TeamSupervisor:
    sup = TeamSupervisor.__new__(TeamSupervisor)
    sup.handle_runs = handle  # type: ignore[method-assign]
    sup._log = lambda event, kw: said.append(event)
    sup._folder_orders = {}
    return sup


def test_runs_are_looked_for_right_after_a_tick_and_then_every_second():
    clock, seen, said = Clock(), [], []
    supervisor(lambda: seen.append(clock.now), said).await_runs(
        5, 1, lambda: clock.now, clock.sleep
    )
    assert seen == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0] and said == []


def test_a_failing_look_does_not_stop_the_loop():
    clock, said = Clock(), []

    def boom() -> None:
        raise RuntimeError("x")

    supervisor(boom, said).await_runs(2, 1, lambda: clock.now, clock.sleep)
    assert said == ["tick_error"] * 3 and clock.now == 2


def test_a_hub_that_is_down_is_said_once_not_every_second():
    said: list[str] = []
    sup = TeamSupervisor.__new__(TeamSupervisor)
    sup._log, sup._poll_error, sup.host = lambda event, kw: said.append(event), "", "mini"

    class Api:
        down = True

        def list_requested_runs(self, host: str) -> list[dict[str, Any]]:
            if self.down:
                raise ApiError(503, "down", "hub is down")
            return []

    sup.api = Api()  # type: ignore[assignment]
    for _ in range(3):
        sup.handle_runs()
    assert said == ["runs_poll_failed"]
    sup.api.down = False  # type: ignore[attr-defined]
    sup.handle_runs()
    sup.api.down = True  # type: ignore[attr-defined]
    sup.handle_runs()
    assert said == ["runs_poll_failed"] * 2
