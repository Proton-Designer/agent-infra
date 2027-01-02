"""CHANNEL-PLUGIN: does this session really carry a channel? Nothing answers a server that Claude Code registered it, so the proof is what
the nearest Claude above us was started with: `--channels plugin:agent-hub@agent-infra` (and the managed settings file lets that plugin be a
channel) or the development flag naming a hub server. Anything else (an old Claude Code that does not know the flag, the managed file
missing, a plugin that is not enabled) is "wanted, not registered": the pusher stays off and the hooks keep the doorbell, and the hub is told
so, so a health check can name the session. Command lines only; nothing of the session's content is read or sent."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from hub_channel.standdown import ON, Parents, _is_claude, _ps

PLUGIN_CHANNEL = "plugin:agent-hub@agent-infra"


def managed_path(platform: str = sys.platform) -> Path:
    """Where Claude Code reads managed settings on this system."""
    if platform == "darwin":
        return Path("/Library/Application Support/ClaudeCode/managed-settings.json")
    return Path("/etc/claude-code/managed-settings.json")


MANAGED = managed_path()


@dataclass(frozen=True)
class Registration:
    wanted: bool  # the launcher asked for push (HUB_CHANNEL_PUSH=1)
    registered: bool  # and the session was started so that Claude Code listens
    via: str  # plugin | dev | ""
    reason: str  # why not, one short word group (never content)

    def body(self) -> dict[str, Any]:
        return asdict(self)


def managed_problem(path: Path | None = None) -> str:
    """ "" when the managed settings file lets the agent-hub plugin be a channel (the same rule as scripts/managed_channel_ok.py)."""
    import json

    path = path or Path(os.environ.get("MANAGED_SETTINGS") or MANAGED)
    try:
        data = json.loads(path.read_text())
    except OSError:
        return "managed settings file missing"
    except ValueError:
        return "managed settings file unreadable"
    if data.get("channelsEnabled") is not True:
        return "channelsEnabled is not true"
    if {"marketplace": "agent-infra", "plugin": "agent-hub"} not in (
        data.get("allowedChannelPlugins") or []
    ):
        return "agent-hub not in allowedChannelPlugins"
    return ""


# What may sit between the server and the Claude that started it: the launcher (`uv run ...`) and shell wrappers. Anything else (a pytest
# process, a script, another service) means something other than Claude Code started us, however far up a `claude` is: a test run inside
# an agent's pane must not read that pane's own Claude flags as ours.
WRAPPERS = frozenset({"uv", "uvx", "env", "nice", "sh", "bash", "zsh", "node"})


def _claude_command(pid: int, parents: Parents) -> str:
    for _ in range(6):
        if pid <= 1:
            break
        up, command = parents(pid)
        if _is_claude(command):
            return command
        if Path((command.split() or [""])[0]).name not in WRAPPERS:
            break
        pid = up
    return ""


def detect(
    env: Mapping[str, str] | None = None,
    pid: int | None = None,
    parents: Parents = _ps,
    managed: str | None = None,
) -> Registration:
    env = os.environ if env is None else env
    if env.get("HUB_CHANNEL_PUSH", "") not in ON:
        return Registration(False, False, "", "")
    command = _claude_command(os.getppid() if pid is None else pid, parents)
    if not command:  # a harness or a test started us: nothing to check, it pushes as it always did
        return Registration(True, True, "", "")
    if re.search(r"--dangerously-load-development-channels\s+\S*server:", command):
        return Registration(True, True, "dev", "")
    if re.search(rf"--channels(?:\s+|=)\S*{re.escape(PLUGIN_CHANNEL)}", command):
        why = managed_problem() if managed is None else managed
        return Registration(True, not why, "plugin", why)
    return Registration(True, False, "", "started without --channels")


REPORT_S = 60.0


async def report_forever(link: Any, reg: Registration, interval_s: float = REPORT_S) -> None:
    """Tell the hub what this session carries at start and every `interval_s` (a live report is how the hub knows it is still there).
    Never raises into the server: the hub being down only means the next try."""
    import asyncio

    while True:
        try:
            await link.put_channel(reg.body())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the hub is down or the token is not there yet
            pass
        await asyncio.sleep(interval_s)
