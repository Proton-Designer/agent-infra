#!/usr/bin/env python3
"""Does a correction change the scratch pad's next decision? The forty held-back notes of router_cases.py go to the router twice:
with no lesson, and with the ten corrections (each on another note) picked as the pad picks them. Prints right / asked / wrong.

    PYTHONPATH=. uv run python scripts/router_replay.py --account <claude config folder> [--binary claude]      80 Haiku sessions"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from hub.scratch import router
from hub.sorter.session import SorterDown
from scripts.router_cases import CASES, WHO


def lessons() -> list[router.Lesson]:
    return [router.Lesson(note, to) for to, note, _ in CASES.values()]


async def replay(ask: router.Haiku, learned: list[router.Lesson]) -> dict[str, int]:
    who = tuple(router.Who(*w) for w in WHO)
    out = {"right": 0, "asked": 0, "wrong": 0}
    for to, _, notes in CASES.values():
        for note in notes:
            q = router.Question(note, who, lessons=router.nearest(note, learned))
            try:
                route = router.check(await ask.ask(q), q)[0]
            except SorterDown:
                route = router.check([], q)[0]
            out["asked" if route.to is None else "right" if route.to == to else "wrong"] += 1
    return out


async def run(binary: str, account: str) -> None:
    ask = router.ClaudeRouter(binary, account)
    for name, learned in (("before (no correction)", []), ("after (10 corrections)", lessons())):
        print(name, await replay(ask, learned), "of 40", flush=True)


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--account", required=True)
    p.add_argument("--binary", default="claude")
    a = p.parse_args()
    asyncio.run(run(a.binary, str(Path(a.account).expanduser())))


if __name__ == "__main__":
    main()
