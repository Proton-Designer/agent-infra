"""Run the public app on its own loopback port inside the hub's event loop."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Iterator
from typing import Any

import uvicorn

log = logging.getLogger("hub.public")

# How long stop() lets connections drain before it cuts them. A held stream (an MCP GET stream, the console's live-activity SSE) only
# ends when the hub's MCP session managers shut down, which happens AFTER this server stops: waiting for it is a deadlock that used to
# end in a 10 s TimeoutError ("Application shutdown failed", exit 3) and a delayed launchd restart.
STOP_GRACE_S = 1.0
STOP_CANCEL_S = 0.5


class _Server(uvicorn.Server):
    """A second server in the same process must not take over the main server's signal handling."""

    def install_signal_handlers(self) -> None:  # older uvicorn
        return None

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:  # newer uvicorn
        yield


async def start(app: Any, port: int) -> tuple[_Server, asyncio.Task[None]]:
    cfg = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=port,
        log_level="warning",
        lifespan="off",
        access_log=False,
        timeout_graceful_shutdown=1,
    )
    server = _Server(cfg)
    task = asyncio.create_task(server.serve())
    return server, task


async def stop(
    server: _Server,
    task: asyncio.Task[None],
    grace_s: float = STOP_GRACE_S,
    cancel_s: float = STOP_CANCEL_S,
) -> None:
    """Close the public server in about `grace_s`: ask it to exit, let idle connections drain, then force it (uvicorn's force_exit
    drops held streams) and finally cancel its task. Never raises: a slow public server must not fail the hub's own shutdown."""
    server.should_exit = True
    try:
        await asyncio.wait_for(asyncio.shield(task), grace_s)
        return
    except TimeoutError:
        log.warning("public server still draining after %.1fs: forcing it closed", grace_s)
    except asyncio.CancelledError:
        raise
    except Exception:  # serve() itself failed: it is stopped either way
        log.exception("public server ended with an error")
        return
    server.force_exit = True
    try:
        await asyncio.wait_for(asyncio.shield(task), cancel_s)
        return
    except Exception:  # noqa: BLE001  (timeout, or serve() failing while it closes)
        pass
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError, Exception):
        await asyncio.wait_for(task, cancel_s)
