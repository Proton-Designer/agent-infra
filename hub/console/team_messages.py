"""The team page Messages panel (TASK-165): a chat as ayman with the team lead (default), any other member, or the team room.

One thread = one hub room: a DM (`dm_room_id(ayman, member)`) or the team room. Reads go through channels.room_detail (the same
envelope dicts the Chat tab shows); sends go through the normal message service (send_dm / send_message), so contact policy, size,
hop limits and audit apply, and the message is the owner's: owner_verified by sender identity (the console session), never by text."""

from __future__ import annotations

from typing import Any

from hub.console import channels
from hub.db.conn import Database
from hub.rooms.service import dm_room_id

ROOM = "room"  # the `with` value that means the team room


def pick(team: dict[str, Any], want: str, owner: str = "ayman") -> tuple[str, str]:
    """(kind, id) of the thread to show: `dm`+member id, or `room`+room id. Default: the lead; no lead -> the team room."""
    ids = [m["agent_id"] for m in team.get("members", []) if m["agent_id"] != owner]
    if want == ROOM and team.get("room_id"):
        return "room", team["room_id"]
    if want in ids:
        return "dm", want
    lead = str(team.get("lead_agent_id") or "")
    if lead and lead in ids:
        return "dm", lead
    return ("room", team["room_id"]) if team.get("room_id") else ("dm", ids[0] if ids else "")


async def pills(db: Database, team: dict[str, Any], owner: str = "ayman") -> list[dict[str, Any]]:
    """Switcher entries: the lead first, then the other members, then the team room; each with its unread count."""
    unread = {r["id"]: (r["unread"] or 0) for r in await channels.rooms_list(db, owner)}
    lead = team.get("lead_agent_id")
    ms = [m for m in team.get("members", []) if m["agent_id"] != owner]
    ms.sort(key=lambda m: (m["agent_id"] != lead, m.get("name") or m["agent_id"]))
    out = [
        {
            "with": m["agent_id"],
            "label": m.get("name") or m["agent_id"],
            "sub": "lead" if m["agent_id"] == lead else (m.get("role_title") or ""),
            "unread": unread.get(dm_room_id(owner, m["agent_id"]), 0),
            "status": m.get("status") or "",
        }
        for m in ms
    ]
    # a distinct avatar per member: the part after the team prefix (lead, 1, 2...) and a colour slot
    for i, p in enumerate(out):
        p["initials"] = (p["label"].split("-")[-1] or p["label"])[:2].upper()
        p["tone"] = i % 5
    if team.get("room_id"):
        out.append(
            {
                "with": ROOM,
                "label": "Team room",
                "sub": "everyone",
                "unread": unread.get(team["room_id"], 0),
                "status": "",
                "initials": "#",
                "tone": 0,
            }
        )
    return out


async def thread(
    db: Database, team: dict[str, Any], want: str, owner: str = "ayman"
) -> dict[str, Any]:
    kind, ident = pick(team, want, owner)
    room_id = team["room_id"] if kind == "room" else dm_room_id(owner, ident) if ident else ""
    room = await channels.room_detail(db, room_id, owner) if room_id else None
    if room and room["i_am_member"] and room["messages"]:  # looking at the thread reads it
        await channels.mark_room_read(db, room_id, owner, max(m["seq"] for m in room["messages"]))
    return {
        "kind": kind,
        "with": ROOM if kind == "room" else ident,
        "room_id": room_id,
        "messages": room["messages"] if room else [],
        "pills": await pills(db, team, owner),
        "mentionable": room["mentionable"] if room else [],
        "title": "the team room" if kind == "room" else ident,
    }
