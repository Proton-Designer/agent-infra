"""Entry point: `python -m hub_channel` (Claude Code launches this over stdio)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
from typing import Any

from hub_channel.config import from_env
from hub_channel.context import ContextReporter
from hub_channel.link import HubLink
from hub_channel.push import Pusher
from hub_channel.registration import detect, report_forever
from hub_channel.server import MAX_LINE, ChannelServer
from hub_channel.standdown import other_server, tools_elsewhere
from hub_channel.token import resolve_token


class _JsonFormatter(logging.Formatter):
    """Structured JSON on stderr: level, logger, message and `extra` ids/counters only."""

    _SKIP = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        out.update({k: v for k, v in record.__dict__.items() if k not in self._SKIP})
        return json.dumps(out, default=str)


async def amain() -> None:
    settings = from_env()
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(_JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)

    loop = asyncio.get_running_loop()
    reader = asyncio.StreamReader(limit=MAX_LINE)
    await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    write_lock = asyncio.Lock()

    async def write(msg: dict[str, Any]) -> None:
        data = (json.dumps(msg, ensure_ascii=False) + "\n").encode()
        async with write_lock:
            await loop.run_in_executor(None, os.write, 1, data)

    link = HubLink(settings.mcp_url, lambda: resolve_token(settings))
    stood_down = (
        other_server()
    )  # the plugin's copy beside the session's own hub server does nothing at all
    tools_from = (
        "" if stood_down else tools_elsewhere()
    )  # CHANNELS-FOR-TEAM: push beside their tools
    server = ChannelServer(link, settings, write, stood_down, tools_from)
    if stood_down:
        logging.getLogger("hub_channel").info("standing down: the session has its own hub server")
        await server.serve(reader)
        return
    await link.start()
    reg = detect()  # CHANNEL-PLUGIN: push only where Claude Code was started to listen; the hub is told either way
    pusher_task = (
        asyncio.create_task(Pusher(link, server, settings).run())
        if settings.push and reg.registered
        else None
    )
    report_task = asyncio.create_task(report_forever(link, reg)) if reg.wanted else None
    # TASK-194: my own context use, from my own transcript; beside another hub server that one reports it
    ctx_task = None if tools_from else asyncio.create_task(ContextReporter(link, settings).run())
    try:
        await server.serve(reader)
    finally:
        if report_task:
            report_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await report_task
        if ctx_task:
            ctx_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await ctx_task
        if pusher_task:
            pusher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await pusher_task
        await link.close()


def main() -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(amain())


if __name__ == "__main__":
    main()
