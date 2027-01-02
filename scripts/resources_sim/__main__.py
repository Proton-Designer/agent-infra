"""`python -m scripts.resources_sim [--days N] [--seed S] [--faults] [--replay]`: exit 1 when a rule broke, or when a planted
fault went unseen. `--replay` reads this machine's own records; nothing of them is written anywhere."""

from __future__ import annotations

import argparse
import functools
import os
import sys
import tempfile
import time
from pathlib import Path

from hub_teams import jobs
from scripts.resources_sim import frame, line

FAULT_DAYS = (
    2000  # the rarest of them first shows after some 200 days; a run stops at the first broken rule
)


KINDS = {"line": (line, jobs, "module")}  # the kind, what it drives, how it takes it


def planted(kind: str = "line", days: int = FAULT_DAYS) -> dict[str, bool]:
    """Each fault of one kind, and whether the simulation saw it."""
    sim, real, argument = KINDS[kind]
    out = {}
    for name, (old, new) in sim.FAULTS.items():
        day = functools.partial(sim.day, **{argument: frame.broken_module(real, old, new)})
        out[name] = frame.simulate(day, days, stop_at=1).broken > 0
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.resources_sim")
    ap.add_argument("--days", type=int, default=5000)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument(
        "--faults", action="store_true", help="plant each fault and see that it is caught"
    )
    ap.add_argument("--replay", action="store_true", help="run over this machine's recorded jobs")
    ap.add_argument("--kind", choices=[*KINDS, "all"], default="all")
    args = ap.parse_args(argv)
    began = time.monotonic()
    bad = 0
    kinds = list(KINDS) if args.kind == "all" else [args.kind]
    for kind in kinds:
        started = time.monotonic()
        got = frame.in_parallel(KINDS[kind][0].day, args.days, args.seed)
        print(f"{kind}: {got.days} days, {got.steps} steps, {got.broken} broken rules, {time.monotonic() - started:.1f} s; {got.seen}")  # fmt: skip
        for shown in got.shown:
            print(f"  {shown}")
        bad += got.broken
        if args.faults:
            for name, seen in planted(kind).items():
                print(f"fault {'caught' if seen else 'NOT CAUGHT'}: {name}")
                bad += not seen
    if args.replay and "line" in kinds:
        waits = (
            Path(os.environ.get("AGENT_JOBS_DIR") or "~/.local/state/agent-jobs").expanduser()
            / "waits.jsonl"
        )
        played = line.recorded(waits) if waits.exists() else []
        for slots in (2, 1) if played else ():  # the second slot opens only with memory to spare
            with tempfile.TemporaryDirectory(prefix="resources-sim-") as tmp:
                rows, replayed = line.side_by_side(played, Path(tmp), slots=slots)
            print("\n".join(rows))
            print(f"line replay: {replayed.broken} broken rules in {replayed.steps} picks")
            bad += replayed.broken
    print(f"all in {time.monotonic() - began:.1f} s")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
