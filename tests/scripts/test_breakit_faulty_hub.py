"""The drill's fault switch: an ended loop is seen as ended by the hub's own watch, a stalled one as silent, no fault changes nothing."""

from __future__ import annotations

import asyncio
from pathlib import Path

from hub import alive
from scripts.breakit import faulty_hub


async def _passes() -> None:
    while True:
        alive.beat()
        await asyncio.sleep(0.01)


async def _run(tmp_path: Path, said: str) -> tuple[alive.Alive, asyncio.Task[None]]:
    hub = alive.open_hub()
    fault = tmp_path / "fault"
    task = alive.start(
        "doorbells", 0.2, faulty_hub.under_test("doorbells", _passes(), fault, every_s=0.01)
    )
    await asyncio.sleep(0.05)
    assert not hub.late()
    fault.write_text(said)
    await asyncio.sleep(0.4)
    return hub, task


async def test_an_ended_loop_is_ended_and_the_switch_is_spent(tmp_path: Path) -> None:
    hub, task = await _run(tmp_path, "end doorbells")
    assert task.done() and [(p.name, p.ended) for p in hub.late()] == [("doorbells", True)]
    assert not (tmp_path / "fault").exists()


async def test_a_stalled_loop_is_silent_but_not_ended(tmp_path: Path) -> None:
    hub, task = await _run(tmp_path, "stall doorbells")
    assert not task.done() and [(p.name, p.ended) for p in hub.late()] == [("doorbells", False)]
    task.cancel()


async def test_a_fault_for_another_loop_changes_nothing(tmp_path: Path) -> None:
    hub, task = await _run(tmp_path, "end rules")
    assert not task.done() and not hub.late()
    task.cancel()
