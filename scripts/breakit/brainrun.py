"""The copy's two Brain services: the real code, with no Google Drive and no Neo4j behind it. `mcp`: notes cannot be read and
the graph does not answer. `indexer`: an empty Drive in memory and a graph in memory. Only the drill runs this."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path


def run_mcp() -> None:
    import uvicorn

    import brain.mcp.__main__ as mcp
    from brain.mcp.reader import Neo4jReader
    from brain.mcp.source import NotConfiguredSource

    mcp.note_source = lambda s: NotConfiguredSource()  # never looks for a Google credential
    if not os.environ.get(
        "DRILL_REAL_PING"
    ):  # with no graph the real ping takes 30 s, longer than any check waits

        async def no_graph(self: Neo4jReader) -> bool:
            return False

        Neo4jReader.ping = no_graph  # type: ignore[method-assign]
    settings = mcp.BrainMcpSettings()
    uvicorn.run(mcp.build(), host=settings.host, port=settings.port, timeout_graceful_shutdown=2)  # type: ignore[arg-type]


def run_indexer() -> None:
    from brain import service
    from brain.config import BrainSettings
    from brain.drive import DriveError, FakeDrive
    from brain.indexer import Indexer
    from brain.rebuild_diff import MemoryGraph

    class Graph(MemoryGraph):
        async def close(self) -> None:
            pass

    data = Path(os.environ["AGENT_INFRA_DATA"])
    flag, emptied, held = (data / n for n in ("indexer-loop-dead", "graph-emptied", "graph-notes"))
    real = Indexer.run_forever
    away, added = data / "drive-away", []

    async def run_until_told(self: Indexer, stop: asyncio.Event | None = None) -> None:
        """The real loop, which the file `indexer-loop-dead` ends with an error, as a fault in it would."""
        loop = asyncio.create_task(real(self, stop))
        while not loop.done() and not flag.exists():
            await asyncio.wait({loop}, timeout=1)
            # the row google-away-indexer: Google refuses, and a note is added meanwhile. The refusals end with the outage:
            # nothing may stay queued behind it, or "Google is back" would not be true
            drive._faults.clear()  # noqa: SLF001
            if away.exists():
                drive.fail_next("list_changes", 503, times=1000)
                if not added:
                    added.append(
                        drive.add_file("added while away.md", "x", settings.root_folder_id)
                    )
            if emptied.exists():  # the row graph-emptied: everything gone from the graph, the indexer's own list stays
                emptied.unlink()
                graph.notes.clear()
                graph.edges.clear()
            held.write_text(str(len(graph.notes)))
        if flag.exists():
            flag.unlink()
            loop.cancel()
            raise RuntimeError("the drill ended the indexer's loop")
        await loop

    Indexer.run_forever = run_until_told  # type: ignore[method-assign]
    away = Path(os.environ["AGENT_INFRA_DATA"]) / "google_away"

    class Drive(FakeDrive):
        def list_changes(self, *args, **kwargs):
            if away.exists():  # Google cannot be reached: every look for changes fails
                raise DriveError(503, "backendError")
            return super().list_changes(*args, **kwargs)

    settings, drive, graph = BrainSettings(), Drive(), Graph(strict=False)
    if os.environ.get(
        "DRILL_NOTES"
    ):  # without them it is a Drive with no Brain folder: every poll fails
        settings.root_folder_id = drive.add_folder("Brain")
        for i in range(int(os.environ["DRILL_NOTES"])):
            drive.add_file(f"note {i}.md", "x", settings.root_folder_id)
    service.open_drive = lambda settings: drive
    service.load_graph = lambda settings: graph
    asyncio.run(service.serve(settings))


if __name__ == "__main__":
    {"mcp": run_mcp, "indexer": run_indexer}[sys.argv[1]]()
