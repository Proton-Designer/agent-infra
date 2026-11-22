"""A persistent count of agent runs in the last 24 h (TASK-040): the daily run cap survives a restart, so a crash
loop under KeepAlive cannot reset it and burn the subscription's Agent SDK credit. Wall-clock epochs in a 0600 JSON
file written atomically; an unreadable or corrupt file counts as FULL (fail closed) for one day's worth of runs."""

from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Callable
from pathlib import Path

DAY_S = 86400.0


class RunLedger:
    def __init__(
        self, path: Path | None, max_runs: int, wall: Callable[[], float] = time.time
    ) -> None:
        self.path, self.max_runs, self._wall = path, max_runs, wall
        self._runs: list[float] = []
        self._load()

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            raw = json.loads(self.path.read_text())
            runs = [float(x) for x in raw["runs"]]
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError):
            self._runs = [self._wall()] * self.max_runs  # corrupt: fail closed until it ages out
            return
        self._runs = runs
        self._prune()

    def _prune(self) -> None:
        cutoff = self._wall() - DAY_S
        self._runs = [t for t in self._runs if t > cutoff]

    def allowed(self) -> bool:
        self._prune()
        return len(self._runs) < self.max_runs

    def count(self) -> int:
        self._prune()
        return len(self._runs)

    def record(self) -> None:
        """Call when a run STARTS (before the agent is invoked): a crash mid-run still counts."""
        self._prune()
        self._runs.append(self._wall())
        self._save()

    def _save(self) -> None:
        if self.path is None:
            return
        with contextlib.suppress(OSError):  # an unwritable state file must not stop the worker
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"runs": self._runs}, f)
            os.replace(tmp, self.path)
