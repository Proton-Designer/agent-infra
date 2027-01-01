"""The graph was emptied or its files were lost, and nobody would notice: a poll only brings what CHANGED, so search would answer with
next to nothing until somebody ran `brain rebuild`. After each good poll the indexer's own list of files is held against the graph:
it knows files and the graph has no note at all, twice in a row = emptied.

BRAIN_REFILL: `practice` (default) says so and does nothing; `on` rebuilds from Drive, at most once a day; `off` does not look. The
graph is derived (ADR 0001), so a rebuild loses nothing. A graph that is only partly wrong is not for here: `brain nightly` compares
it note by note and says so."""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from brain.indexer import Indexer

log = logging.getLogger("brain.refill")

MODES = ("off", "practice", "on")
TIMES_IN_A_ROW = 2
NOT_AGAIN_S = 24 * 3600.0
KEY = "refilled_at"  # indexer.db: when it last rebuilt by itself (epoch seconds)


class Refill:
    def __init__(self, mode: str = "off") -> None:
        self.mode = mode
        self._seen = 0
        self._said = False

    async def after_a_good_poll(self, idx: Indexer) -> None:
        if self.mode == "off":
            return
        known = len(await idx.state.all_files())
        if known == 0 or await idx.graph.note_count() > 0:
            self._seen, self._said = 0, False
            return
        self._seen += 1
        if self._seen < TIMES_IN_A_ROW:
            return
        last = float(await idx.state.get(KEY) or 0)
        again = 0 <= time.time() - last < NOT_AGAIN_S
        if self.mode != "on" or again:
            if not self._said:
                why = "it was rebuilt less than a day ago" if again else "BRAIN_REFILL=practice"
                log.error("the graph is empty, %d files are known: not rebuilt (%s)", known, why)
                self._said = await self._tell(idx, "graph_emptied", known)
            return
        log.error("the graph is empty, %d files are known: rebuilding from Drive", known)
        await idx.bootstrap(rebuild=True)
        await idx.state.set(KEY, str(time.time()))
        self._seen = 0
        await self._tell(idx, "graph_rebuilt", await idx.graph.note_count())

    async def _tell(self, idx: Indexer, kind: str, value: int) -> bool:
        return await idx.alerts.say(kind, value) if idx.alerts else True
