"""Run the public app on its own loopback port inside the hub's event loop."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

import uvicorn


class _Server(uvicorn.Server):
    """A second server in the same process must not take over the main server's signal handling."""

    def install_signal_handlers(self) -> None:  # older uvicorn
        return None

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:  # newer uvicorn
        yield


async def start(app: Any, port: int) -> tuple[_Server, asyncio.Task[None]]:
    cfg = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="off", access_log=False
    )
    server = _Server(cfg)
    task = asyncio.create_task(server.serve())
    return server, task


async def stop(server: _Server, task: asyncio.Task[None]) -> None:
    server.should_exit = True
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
