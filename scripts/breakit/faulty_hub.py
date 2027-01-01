"""The copy's hub, with one more thing: a loop of it can be ended or stalled from outside, by writing `end <loop name>` or
`stall <loop name>` to the file DRILL_FAULT. The file is removed when the fault is set off, so a restarted hub is whole again.
Only the drill runs this."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

from hub import alive, serve


def _set_off(name: str, fault: Path) -> str:
    """ "end" or "stall" when the file asks for it of this loop, which also removes the file; else ""."""
    try:
        said = fault.read_text().strip()
    except OSError:
        return ""
    if said not in (f"end {name}", f"stall {name}"):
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


if __name__ == "__main__":
    arm(Path(os.environ["DRILL_FAULT"]))
    raise SystemExit(serve.main(sys.argv[1:]))
