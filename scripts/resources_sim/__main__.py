"""`python -m scripts.resources_sim [--days N] [--seed S] [--faults] [--replay]`: exit 1 when a rule broke, or when a planted
fault went unseen. `--replay` reads this machine's own records; nothing of them is written anywhere."""

from __future__ import annotations

import argparse
import functools
import sys
import tempfile
import time
from pathlib import Path

from hub_teams import registry
from scripts import resources_clean
from scripts.resources_sim import frame, trim

FAULT_DAYS = (
    2000  # the rarest of them first shows after some 200 days; a run stops at the first broken rule
)


def planted(days: int = FAULT_DAYS) -> dict[str, bool]:
    """Each fault, and whether the simulation saw it."""
    out = {}
    for name, (old, new) in trim.FAULTS.items():
        module = frame.broken_module(resources_clean, old, new)
        day = functools.partial(trim.day, clean=module)
        out[name] = frame.simulate(day, days, stop_at=1).broken > 0
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.resources_sim")
    ap.add_argument("--days", type=int, default=5000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument(
        "--faults", action="store_true", help="plant each fault and see that it is caught"
    )
    ap.add_argument(
        "--replay", action="store_true", help="run over this machine's recorded disk readings"
    )
    args = ap.parse_args(argv)
    began = time.monotonic()
    bad = 0
    got = frame.in_parallel(trim.day, args.days, args.seed)
    print(f"trim: {got.days} days, {got.steps} passes, {got.broken} broken rules, {time.monotonic() - began:.1f} s; {got.seen}")  # fmt: skip
    for line in got.shown:
        print(f"  {line}")
    bad += got.broken
    if args.faults:
        for name, seen in planted().items():
            print(f"fault {'caught' if seen else 'NOT CAUGHT'}: {name}")
            bad += not seen
    if args.replay:
        state = registry.state_dir()
        readings = trim.recorded(state / "health.jsonl", state / "supervisor.log")
        replayed = frame.Result()
        with tempfile.TemporaryDirectory(prefix="resources-sim-") as tmp:
            trim.replay(readings, Path(tmp), replayed)
        print(f"replay: {replayed.broken} broken rules; {replayed.seen}")
        for line in replayed.shown:
            print(f"  {line}")
        bad += replayed.broken
    print(f"all in {time.monotonic() - began:.1f} s")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
