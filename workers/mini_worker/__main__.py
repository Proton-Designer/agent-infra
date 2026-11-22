"""`python -m workers.mini_worker` (launchd runs this)."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
from typing import Any

import httpx

from workers.mini_worker.config import ConfigError, from_env, resolve_api_env, resolve_token
from workers.mini_worker.hubapi import HubApi
from workers.mini_worker.runner import SdkRunner
from workers.mini_worker.worker import Worker


class JsonFormatter(logging.Formatter):
    _SKIP = set(logging.LogRecord("", 0, "", 0, "", None, None).__dict__) | {"message", "asctime"}

    def format(self, record: logging.LogRecord) -> str:
        out: dict[str, Any] = {
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        out.update({k: v for k, v in record.__dict__.items() if k not in self._SKIP})
        return json.dumps(out, default=str)


async def amain() -> int:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = from_env()
        token = resolve_token(settings)
        if not token:
            raise ConfigError(
                "no worker token (HUB_WORKER_TOKEN_FILE or Keychain item agent-hub-worker)"
            )
        api_env = resolve_api_env(settings)
    except ConfigError as e:
        logging.getLogger("mini_worker").error("bad configuration: %s", e)
        return 2
    settings.cwd.mkdir(
        mode=0o700, parents=True, exist_ok=True
    )  # an empty scratch dir for the agent
    async with httpx.AsyncClient(base_url=settings.hub_url, timeout=30) as client:
        worker = Worker(
            settings,
            HubApi(client, lambda: resolve_token(settings)),
            SdkRunner(),
            lambda: resolve_token(settings),
            api_env,
        )
        task = asyncio.create_task(worker.run())
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
        await stop.wait()
        task.cancel()  # a running task is reported failed("worker_stopped") before we exit
        await asyncio.gather(task, return_exceptions=True)
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
