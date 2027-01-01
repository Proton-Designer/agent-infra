"""What every kind of action shares: the seeds, the list of commands no kind may ever run, the result, and loading the real
module with one rule broken (a fault the simulation has to catch, or it proves nothing)."""

from __future__ import annotations

import importlib.util
import re
import sys
import tempfile
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

# never, whatever the kind: starting or stopping the machine Docker runs in, removing or stopping anything of Docker's, killing
NEVER = re.compile(
    r"^(colima (start|stop|restart|delete)\b|docker (\S+ )*?(rm|rmi|prune|stop|kill|down)\b|(\S*/)?(rm|kill|killall|pkill)\b"
    r"|git (\S+ )*?push\b)"
)
KEPT = 10  # this many broken rules are shown; all are counted


@dataclass
class Result:
    days: int = 0
    steps: int = 0
    broken: int = 0
    shown: list[str] = field(default_factory=list)
    seen: dict[str, int] = field(default_factory=dict)  # what the days held, so an empty run shows

    def add(self, seed: int, at_s: float, rule: str) -> None:
        self.broken += 1
        if len(self.shown) < KEPT:
            self.shown.append(f"day {seed} at {int(at_s // 3600):02d}:{int(at_s % 3600 // 60):02d}: {rule}")  # fmt: skip

    def count(self, what: str, n: int = 1) -> None:
        self.seen[what] = self.seen.get(what, 0) + n

    def merge(self, other: Result) -> None:
        self.days, self.steps, self.broken = (
            self.days + other.days,
            self.steps + other.steps,
            self.broken + other.broken,
        )
        self.shown = (self.shown + other.shown)[:KEPT]
        for what, n in other.seen.items():
            self.count(what, n)


Day = Callable[
    [int, Path, Result], None
]  # one seeded day: its seed, an empty folder, where to write


def in_parallel(day: Day, days: int, seed: int = 0, workers: int = 4) -> Result:
    """The same days as `simulate`, shared between processes (each day stands on its own seed, so the result is the same).
    `day` must be a module's own function: a broken module cannot be handed to another process."""
    size = max(1, days // (workers * 4))
    starts = range(seed, seed + days, size)
    total = Result()
    with ProcessPoolExecutor(workers) as pool:
        for part in pool.map(
            simulate, [day] * len(starts), [min(size, seed + days - s) for s in starts], starts
        ):
            total.merge(part)
    return total


def simulate(day: Day, days: int, seed: int = 0, stop_at: int = 0) -> Result:
    """`days` days from `seed` on. `stop_at` > 0: give up once that many rules broke (enough for a planted fault)."""
    result = Result()
    with tempfile.TemporaryDirectory(prefix="resources-sim-") as tmp:
        folder = Path(tmp)
        for n in range(seed, seed + days):
            for old in folder.iterdir():
                old.unlink()
            day(n, folder, result)
            result.days += 1
            if stop_at and result.broken >= stop_at:
                break
    return result


def broken_module(module: ModuleType, old: str, new: str) -> ModuleType:
    """The module's own source with `old` (which must occur exactly once) replaced, loaded beside the real one."""
    source = Path(str(module.__file__)).read_text()
    if source.count(old) != 1:
        raise ValueError(f"{module.__name__}: the rule to break is not there exactly once: {old!r}")
    name = f"{module.__name__}__broken"
    spec = importlib.util.spec_from_loader(name, loader=None)
    assert spec is not None
    copy = importlib.util.module_from_spec(spec)
    copy.__file__ = module.__file__
    sys.modules[name] = copy  # dataclasses look their module up while it runs
    try:
        exec(compile(source.replace(old, new), str(module.__file__), "exec"), copy.__dict__)  # noqa: S102 (our own source)
    finally:
        del sys.modules[name]
    return copy
