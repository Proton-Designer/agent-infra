"""CHANNEL-PLUGIN: exit 0 when the managed settings file lets the agent-hub plugin be a channel (channelsEnabled true and
allowedChannelPlugins names agent-infra/agent-hub), else exit 1 with the reason on stdout. Read-only."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

PATH = Path(
    os.environ.get("MANAGED_SETTINGS")
    or "/Library/Application Support/ClaudeCode/managed-settings.json"
)
ENTRY = {"marketplace": "agent-infra", "plugin": "agent-hub"}


def problem(path: Path = PATH) -> str:
    """Why the channel would not register on this machine, or "" when the file is right."""
    if not path.exists():
        return f"{path} does not exist"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return f"{path} is not readable JSON"
    if data.get("channelsEnabled") is not True:
        return "channelsEnabled is not true"
    if ENTRY not in (data.get("allowedChannelPlugins") or []):
        return "allowedChannelPlugins does not name agent-infra/agent-hub"
    return ""


if __name__ == "__main__":
    why = problem()
    if why:
        print(why)
    sys.exit(1 if why else 0)
