"""RM-1c: the memory inside the Docker machine: read only while it runs, never waited for, "not known" when it cannot be had."""

from __future__ import annotations

import threading

import pytest

from hub_teams.resources import docker, judge, readings
from tests.console.test_console import fake_probe, login
from tests.console.test_resource_panel import panel, picture, put

GIB = 1024**3
FREE = """               total        used        free      shared  buff/cache   available
Mem:      2054483968   915120128   749527040     1048576   482344960  1139363840
Swap:              0           0           0
"""


def runner(status: str | None = "", out: str | None = FREE) -> tuple[list[list[str]], docker.Run]:
    asked: list[list[str]] = []

    def run(args: list[str]) -> str | None:
        asked.append(args)
        return status if args == ["status"] else out

    return asked, run


def test_it_reads_what_a_new_container_can_get():
    _, run = runner()
    assert docker.read(run) == (1139363840, 2054483968)  # "available", not "free"


def test_a_stopped_machine_is_not_asked_anything_more():
    asked, run = runner(status=None)
    assert docker.read(run) is None and asked == [["status"]]


def test_what_cannot_be_read_is_not_known_never_zero():
    for out in (None, "", "Mem: x y", "Mem: a b c d e f", "Mem: 0 0 0 0 0 0", "Mem: 10 0 0 0 0 99"):
        assert docker.read(runner(out=out)[1]) is None, out


def test_the_command_failing_or_missing_says_nothing(monkeypatch):
    monkeypatch.setattr(docker, "COLIMA", "/usr/bin/false")
    assert docker._colima(["status"]) is None
    monkeypatch.setattr(docker, "COLIMA", "/nowhere/colima")
    assert docker._colima(["status"]) is None


def test_a_slow_machine_is_not_waited_for_and_not_asked_twice_at_once():
    asked, release = [], threading.Event()

    def slow() -> tuple[int, int]:
        asked.append(1)
        release.wait(10)
        return GIB, 2 * GIB

    m = docker.Machine(read=slow)
    m.look()
    m.look()  # returns at once, while the first is still under way
    assert m.now() is None
    release.set()
    assert m.thread is not None
    m.thread.join(10)
    assert asked == [1] and m.now() == (GIB, 2 * GIB)


def test_an_old_reading_is_dropped_and_so_is_one_after_the_machine_stopped():
    at = [100.0]
    answer: list[tuple[int, int] | None] = [(GIB, 2 * GIB)]
    m = docker.Machine(read=lambda: answer[0], clock=lambda: at[0])

    def take() -> None:
        m.look()
        assert m.thread is not None
        m.thread.join(10)

    take()
    at[0] += docker.FRESH_S
    assert m.now() == (GIB, 2 * GIB)
    at[0] += 1
    assert m.now() is None
    take()
    answer[0] = None
    take()
    assert m.now() is None


def row(machine: tuple[int, int] | None) -> dict:
    r = readings.Reading(at=0.0)
    got = judge.resources(r, None, {}, {"text": "steady"}, {"text": "steady"}, machine)
    return next(x for x in got if x["key"] == "docker")


def test_its_row_says_what_it_would_have_said_and_the_level_stays():
    assert row(None)["free"] is None and row(None)["text"] == "not known"
    assert row((GIB, 2 * GIB))["text"] == "1.0 GB free of 2.0 GB"
    assert "would be" not in str(row((GIB, 2 * GIB)))
    assert "would be tight" in str(row((400 * 1024**2, 2 * GIB)))
    assert "would be danger" in str(row((100 * 1024**2, 2 * GIB)))


@pytest.mark.asyncio
async def test_the_panel_shows_it_under_its_own_name(hub):
    hub.app.state.console_probe = fake_probe()
    c = await login(hub)
    await put(hub, picture(resources=[{**row((400 * 1024**2, 2 * GIB))}]))
    h = await panel(c)
    assert "Docker memory" in h and "0.4 GB free of 2.0 GB" in h and "would be tight" in h
    await put(hub, picture(resources=[row(None)]))
    h = await panel(c)
    assert "Docker memory" in h and "free of" not in h
