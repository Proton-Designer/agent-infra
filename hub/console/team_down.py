"""TEAMS-STOP-RESUME: is the machine a team lives on asleep or offline, so that its buttons have nowhere to act?

One helper, so the rest reads a single answer. The liveness work (TEAMS-ANY-MACHINE, eng2) puts `state: {"key": "down", ...}` on a team
whose machine's supervisor has stopped reporting; the hub then answers a pause/stop/start/resume with a 409 "<machine> is asleep:
<action> when it is open". The console shows the buttons disabled with the same words."""

from __future__ import annotations

from typing import Any

from hub.machines.service import shown


def asleep_machine(team: dict[str, Any]) -> str:
    """The machine's name when the team is Down, else ""."""
    state = team.get("state")
    down = team.get("down")
    if not ((isinstance(state, dict) and state.get("key") == "down") or isinstance(down, dict)):
        return ""
    machine = team.get("machine")  # with the name it reports (teams_db)
    label = machine.get("label") if isinstance(machine, dict) else ""
    return str(label or shown(str(team.get("host") or "")) or "the machine")[:40]
