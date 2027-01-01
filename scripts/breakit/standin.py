"""Stand-ins for brain-mcp and brain-indexer in the drill's own deploy: no Neo4j and no Google, but the health report of the
DEPLOYED code (PYTHONPATH is the deploy folder; run with -P, this folder holds a `copy.py`). The indexer reports Google away
while the file `google_away` exists."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path


def main(argv: list[str]) -> None:
    import uvicorn

    from brain.drive import DriveError
    from brain.indexer import Health, error_source
    from brain.service import create_health_app

    name, port, flag = argv[0], int(argv[1]), Path(argv[2]) / "google_away"
    health = Health()

    async def poll() -> None:
        while True:
            if name == "brain-indexer" and flag.exists():
                health.failed("DriveError 503", error_source(DriveError(503, "backendError")))
            else:
                health.ok_now()
            await asyncio.sleep(0.5)

    async def run() -> None:
        app = create_health_app(health)
        server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        )
        polling = asyncio.create_task(poll())
        try:
            await server.serve()
        finally:
            polling.cancel()

    asyncio.run(run())


if __name__ == "__main__":
    main(sys.argv[1:])
