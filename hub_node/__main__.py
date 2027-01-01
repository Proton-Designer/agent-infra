"""`python -m hub_node` (launchd runs this, see integrations/launchd/)."""

from __future__ import annotations

import asyncio
import json
import logging
import signal
import sys
from typing import Any

from hub_node.client import HubNode
from hub_node.config import ConfigError, from_env, resolve_token
from hub_node.runner import SubprocessRunner
from ops import beats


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
    logging.getLogger("websockets").setLevel(logging.WARNING)
    try:
        settings = from_env()
    except ConfigError as e:
        logging.getLogger("hub_node").error("bad configuration: %s", e)
        return 2
    if not settings.claude:
        logging.getLogger("hub_node").warning(
            "claude not found (HUB_NODE_CLAUDE unset, not on PATH, not in ~/.local/bin): resume wakes will fail "
            "with claude_not_found until it is installed or HUB_NODE_CLAUDE is set"
        )
    if not settings.tmux:
        logging.getLogger("hub_node").warning(
            "tmux not found: tmux wakes will fail with tmux_not_found"
        )
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    beats.start("hub-node", ["link"])  # phase 4: the keeper reads it (ops/keeper_table.py)
    node = HubNode(settings, lambda: resolve_token(settings), SubprocessRunner())
    task = asyncio.create_task(node.run_forever(stop))
    await stop.wait()
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    return 0


def main() -> None:
    raise SystemExit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
