"""TEAMS-STOP-RESUME: is the machine a team lives on asleep or offline, so that its buttons have nowhere to act?

One helper, so the rest reads a single answer. The liveness work (TEAMS-ANY-MACHINE, eng2) puts `state: {"key": "down", ...}` on a team
whose machine's supervisor has stopped reporting; the hub then answers a pause/stop/start/resume with a 409 "<machine> is asleep:
<action> when it is open". The console shows the buttons disabled with the same words."""

from __future__ import annotations

from typing import Any

NAMES = {"mini": "Mac mini", "macbook": "MacBook"}


def asleep_machine(team: dict[str, Any]) -> str:
    """The machine's name when the team is Down, else ""."""
    state = team.get("state")
    down = team.get("down")
    if not ((isinstance(state, dict) and state.get("key") == "down") or isinstance(down, dict)):
        return ""
    host = str(team.get("host") or "")
    return NAMES.get(host, host or "the machine")[:40]
