"""macOS's file-event service (fseventsd) can leak: it reached 20 GB in 34 days and no test or build could start.

Once an hour its footprint is read from `top` (compressed and swapped memory included; the resident size `ps` gives showed 2 of
those 20 GB), off the event loop. Past the limit the hub says so among the system items, with the fix. Nothing is restarted."""

from __future__ import annotations

import asyncio
import logging
import subprocess
import sys
from typing import Any

from hub import alive

log = logging.getLogger("hub.machine_memory")

NAME = "fseventsd"
LIMIT = 5 * 1024**3  # bytes
EVERY_S = 3600.0
# no size in the words: a dismissal holds for these words until the service is small again
SAID = "the macOS file-event service (fseventsd) holds over 5 GB of memory; fix: sudo -n /usr/bin/killall fseventsd"
_UNITS = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3}


def parse(top: str, name: str = NAME) -> int:
    """Bytes held by `name` in the output of `top -l 1 -stats pid,command,mem`; 0 when it is not listed."""
    total = 0
    for line in top.splitlines():
        cells = line.split()
        if len(cells) == 3 and cells[0].isdigit() and cells[1] == name:
            mem = cells[2].rstrip("+-")
            total += int(mem[:-1]) * _UNITS[mem[-1]]
    return total


def _read() -> int:
    if sys.platform != "darwin":  # the leak and this `top` are macOS's own
        return 0
    r = subprocess.run(  # noqa: S603
        ["/usr/bin/top", "-l", "1", "-stats", "pid,command,mem"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return parse(r.stdout)


async def check(app_state: Any) -> None:
    app_state.fseventsd_big = await asyncio.to_thread(_read) > LIMIT


async def loop(app_state: Any, every_s: float = EVERY_S) -> None:
    while True:
        try:
            await check(app_state)
            alive.beat()
        except Exception:  # the next hour tries again; what was last seen stays
            log.exception("could not read the memory of %s", NAME)
        await asyncio.sleep(every_s)
