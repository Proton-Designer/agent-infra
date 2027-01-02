"""The copy's hub, with one more thing: a loop of it can be ended, stalled or made to return from outside, by writing
`end <loop name>`, `stall <loop name>` or `return <loop name>` to the file DRILL_FAULT. The file is removed when the fault is set off, so a restarted hub is whole again.
Only the drill runs this."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import threading
import time
from collections.abc import Coroutine
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from hub import alive, clockguard, serve
from scripts.breakit import guard


def _set_off(name: str, fault: Path) -> str:
    """ "end", "stall" or "return" when the file asks for it of this loop, which also removes the file; else ""."""
    try:
        said = fault.read_text().strip()
    except OSError:
        return ""
    if said not in (f"end {name}", f"stall {name}", f"return {name}"):
        return ""
    fault.unlink(missing_ok=True)
    return said.split(" ", 1)[0]


async def under_test(
    name: str, loop: Coroutine[Any, Any, None], fault: Path, every_s: float = 0.5
) -> None:
    task = asyncio.ensure_future(loop)
    try:
        while not task.done():
            if what := _set_off(name, fault):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                if what == "return":
                    return  # no error: the loop simply is not there any more
                if what == "end":
                    raise RuntimeError("the drill ended this loop")
                await asyncio.Event().wait()  # no pass, no error, no end
            await asyncio.wait({task}, timeout=every_s)
        task.result()
    finally:
        task.cancel()


def arm(fault: Path) -> None:
    real = alive.start

    def start(
        name: str, limit_s: float, loop: Coroutine[Any, Any, None], **kw: Any
    ) -> asyncio.Task[None]:
        return real(name, limit_s, under_test(name, loop, fault), **kw)

    alive.start = start


def arm_forget() -> None:
    """The planted check: a loop that returns is dropped from the list, as the hub did before it named them."""
    real = alive._ended

    def ended(hub: alive.Alive, part: alive.Part, always: bool, task: asyncio.Task[None]) -> None:
        if not always and not task.cancelled() and task.exception() is None:
            hub.parts.remove(part)
            return
        real(hub, part, always, task)

    alive._ended = ended


def _read(file: Path) -> float | None:
    try:
        return float(file.read_text())
    except (OSError, ValueError):
        return None


def arm_life(state: Path) -> None:
    """`die` in the drill's state folder: this start ends itself that many seconds later (every start, while the file is there).
    `clock`: the clock guard's wall clock is that many seconds ahead. The Mac's clock is never touched."""
    if (after := _read(state / "die")) is not None:
        timer = threading.Timer(after, os._exit, [1])
        timer.daemon = True
        timer.start()
    real = clockguard.Guard.holds

    async def holds(self: clockguard.Guard) -> bool:
        ahead = _read(state / "clock")
        self.wall = (lambda: time.time() + ahead) if ahead is not None else time.time
        return await real(self)

    clockguard.Guard.holds = holds  # type: ignore[method-assign]


def arm_slow_start(state: Path) -> None:
    """`slow` in the drill's state folder: this one start takes that many seconds before it serves."""
    if (seconds := _read(state / "slow")) is not None:
        (state / "slow").unlink(missing_ok=True)
        time.sleep(seconds)


def arm_slow(ms: float) -> None:
    """One request of the copy's hub, the list of agents, takes `ms` longer."""
    from hub.app import app

    @app.middleware("http")
    async def slow(request: Any, call_next: Any) -> Any:
        if request.url.path == "/v1/agents":
            await asyncio.sleep(ms / 1000)
        return await call_next(request)


class DrillPush:
    """The off-site alarm's way out (hub/items/push.py), to the drill's own alarm address instead of ntfy: what rings at once goes
    to `<url>`, what is only held for later to `<url>-held`."""

    def __init__(self, url: str) -> None:
        self.url = url

    async def ready(self) -> bool:
        return True

    async def send(self, push_id: str, text: str, at: datetime | None, critical: bool) -> None:
        async with httpx.AsyncClient(timeout=5) as http:
            await http.post(self.url + ("-held" if at else ""), content=text.encode())

    async def cancel(self, push_id: str) -> None: ...

    async def find(self, push_id: str) -> bool:
        return True


def arm_push(url: str) -> None:
    import hub.app

    hub.app.NtfyPush = lambda *_: DrillPush(url)  # type: ignore[assignment,misc]


async def _content(folder: Path, every_s: float) -> None:
    """The planted check: the look at the disk always finds room."""
    while True:
        alive.beat()
        await asyncio.sleep(every_s)


if __name__ == "__main__":
    arm_slow_start(Path(os.environ["DRILL_FAULT"]).parent)
    if os.environ.get("DRILL_PUSH"):
        arm_push(guard.url(os.environ["DRILL_PUSH"]))
    if os.environ.get("DRILL_NO_DISK_LOOK"):
        alive._disk = _content
    if os.environ.get("DRILL_SLOW_MS"):
        arm_slow(float(os.environ["DRILL_SLOW_MS"]))
    if os.environ.get("DRILL_FORGET_RETURNED"):
        arm_forget()
    arm_life(Path(os.environ["DRILL_FAULT"]).parent)
    arm(Path(os.environ["DRILL_FAULT"]))
    raise SystemExit(serve.main(sys.argv[1:]))
