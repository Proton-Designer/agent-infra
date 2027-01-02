"""An emptied graph (brain/refill.py), through the indexer's own loop."""

from __future__ import annotations

import asyncio

import pytest

from brain import refill
from brain.alerts import Alerts
from brain.config import BrainSettings
from brain.drive import FakeDrive
from brain.indexer import Indexer
from brain.state import IndexerState
from tests.brain.fakes import FakeGraph


class Sink:
    def __init__(self) -> None:
        self.said: list[tuple[str, float]] = []
        self.takes = True

    async def notice(self, kind: str, numbers: dict[str, float], ids: list[str]) -> bool:
        if self.takes and kind != "recovered":
            self.said.append((kind, numbers["value"]))
        return self.takes


class Env:
    def __init__(self, mode: str, state: IndexerState) -> None:
        self.drive, self.graph, self.state, self.sink = FakeDrive(), FakeGraph(), state, Sink()
        self.root = self.drive.add_folder("Brain")
        for i in range(3):
            self.drive.add_file(f"n{i}.md", "x", self.root)
        self.mode = mode
        self.start()

    def start(self) -> None:
        self.idx = Indexer(self.drive, self.graph, self.state, self.root, alerts=Alerts(self.sink), refill=self.mode)  # fmt: skip

    async def polls(self, n: int) -> None:
        stop, done = asyncio.Event(), 0

        async def sleep(_: float) -> None:
            nonlocal done
            done += 1
            if done >= n:
                stop.set()

        self.idx.sleep = sleep
        await self.idx.run_forever(stop)

    def empty(self) -> None:
        self.graph.notes.clear()

    @property
    def rebuilds(self) -> int:
        return (
            sum(1 for what, _ in self.graph.log if what == "clear_all") - 1
        )  # the first is the start's


@pytest.fixture
async def make():
    states = []

    async def _make(mode: str) -> Env:
        states.append(await IndexerState.open(":memory:"))
        e = Env(mode, states[-1])
        await e.polls(2)
        assert len(e.graph.notes) == 3 and e.rebuilds == 0 and e.sink.said == []
        return e

    yield _make
    for s in states:
        await s.close()


async def test_switched_on_an_emptied_graph_is_rebuilt_and_told_once(make):
    e = await make("on")
    e.empty()
    await e.polls(1)
    assert e.rebuilds == 0  # once may be a graph in the middle of something
    await e.polls(3)
    assert e.rebuilds == 1 and len(e.graph.notes) == 3
    assert e.sink.said == [("graph_rebuilt", 3)]


async def test_at_most_once_a_day_also_after_a_restart(make, monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(refill.time, "time", lambda: now[0])
    e = await make("on")
    e.empty()
    await e.polls(3)
    e.empty()  # something empties it again and again: a rebuild is not the cure
    e.start()
    await e.polls(5)
    assert e.rebuilds == 1 and e.sink.said == [("graph_rebuilt", 3), ("graph_emptied", 3)]
    now[0] += refill.NOT_AGAIN_S
    await e.polls(1)
    assert e.rebuilds == 2 and len(e.graph.notes) == 3


async def test_in_practice_it_is_only_said_and_said_again_when_the_hub_did_not_take_it(make):
    e = await make("practice")
    e.empty()
    e.sink.takes = False
    await e.polls(3)
    assert e.sink.said == []
    e.sink.takes = True
    await e.polls(4)
    assert e.sink.said == [("graph_emptied", 3)] and e.rebuilds == 0 and not e.graph.notes


async def test_a_brain_without_notes_and_one_switched_off_say_nothing(make):
    e = await make("off")
    e.empty()
    await e.polls(4)
    assert e.sink.said == [] and e.rebuilds == 0
    state = await IndexerState.open(":memory:")
    bare = Env("on", state)
    bare.drive, bare.graph = FakeDrive(), FakeGraph()
    bare.root = bare.drive.add_folder("Brain")
    bare.start()
    await bare.polls(4)
    assert bare.rebuilds == 0 and bare.sink.said == []
    await state.close()


async def test_a_graph_that_does_not_answer_is_a_failed_poll_and_no_empty_graph(make):
    e = await make("on")

    async def away() -> int:
        raise RuntimeError("neo4j unavailable")

    e.graph.note_count = away  # type: ignore[method-assign]
    await e.polls(4)
    assert e.rebuilds == 0 and e.idx.health.last_error


def test_the_setting(monkeypatch):
    monkeypatch.delenv("BRAIN_REFILL", raising=False)
    assert BrainSettings(_env_file=None).refill == "practice"  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        BrainSettings(_env_file=None, refill="maybe")  # type: ignore[call-arg]
