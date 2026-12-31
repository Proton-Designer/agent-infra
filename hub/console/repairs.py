"""NIGHT-7 (item 31): what is wrong with a team member, and the ONE button that repairs it.

Only teams that should be up (running, paused): a stopped team is down on purpose. A sleeping machine is not a fault of its members.
The buttons are the team page's own (member resume, the remove sheet): nothing here changes anything by itself."""

from __future__ import annotations

from typing import Any

from hub.db.conn import Database
from hub.teams import service as teams


async def listed(db: Database, src: Any) -> list[dict[str, Any]]:
    if not (src.available and hasattr(src, "member_action")):
        return []
    out: list[dict[str, Any]] = []
    for row in await src.teams():
        if row.get("status") not in ("running", "paused"):
            continue
        team = await src.team(row["id"])
        if team is None or team.get("asleep"):
            continue
        held = await teams.stopped_members(db, team["id"])
        adopted = team.get("mode") == "adopted"
        for m in team["members"]:
            lead = m["agent_id"] == team["lead_agent_id"]
            if not m.get("agent_ready", True):
                wrong, fix = (
                    "It has no working identity on the hub, but it is still on the roster.",
                    "remove",
                )
            elif m["agent_id"] in held:
                wrong, fix = "You stopped it.", "start"
            elif m.get("status") == "offline":
                wrong, fix = "No window of it is reporting.", "restart"
            else:
                continue
            if fix != "remove" and adopted:  # its sessions are not the hub's to start
                fix = "remove"
            if fix == "remove" and lead:
                fix = ""
            out.append(
                {
                    "team_id": team["id"],
                    "team": team["name"],
                    "agent_id": m["agent_id"],
                    "name": m["name"],
                    "wrong": wrong,
                    "fix": fix,
                }
            )
    return out
