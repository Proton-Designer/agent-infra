"""The copy's two Brain services: the real code, with no Google Drive and no Neo4j behind it. `mcp`: notes cannot be read and
the graph does not answer. `indexer`: an empty Drive in memory and a graph in memory. Only the drill runs this."""

from __future__ import annotations

import asyncio
import os
import sys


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
    from brain.drive import FakeDrive
    from brain.rebuild_diff import MemoryGraph

    class Graph(MemoryGraph):
        async def close(self) -> None:
            pass

    service.open_drive = lambda settings: FakeDrive()
    service.load_graph = lambda settings: Graph(strict=False)
    asyncio.run(service.serve(BrainSettings()))


if __name__ == "__main__":
    {"mcp": run_mcp, "indexer": run_indexer}[sys.argv[1]]()
