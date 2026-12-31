"""The Chat tab (TASK-191, design C): pinned tiles, recent chats grouped Today / Earlier, then the collapsed rows System channels,
Agent-to-Agent and Archived; the open conversation on the right. Read model over rooms_view.build (which already carries the
TASK-187 retention rules) plus the owner's pins. Names and previews are peer text: autoescaped by the templates."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from hub.console import channels, pins, rooms_view, timefmt
from hub.console.service import unread_for_him
from hub.db.conn import Database
from hub.delivery import receipts

PINNED_SHOWN = 9  # tiles drawn; with more, the first 8 and a "+N" tile


def _local_day(ts: str) -> Any:
    try:
        return (
            datetime.fromisoformat(ts.replace("Z", "+00:00"))
            .astimezone(timefmt.now().tzinfo)
            .date()
        )
    except ValueError:
        return None


async def chat_view(db: Database, owner_id: str, open_id: str = "") -> dict[str, Any]:
    v = await rooms_view.build(db, owner_id)
    sec = {s["key"]: s for s in v["sections"]}
    every = [r for s in v["sections"] for r in s["rows"]]
    by_id = {r["id"]: r for r in every}
    order = await pins.pinned_ids(db, owner_id)
    pinned = [
        by_id[i]
        for i in order
        if i in by_id and by_id[i]["section"] != "archive" and not by_id[i]["reason"]
    ]
    pinned_set = {r["id"] for r in pinned}
    for r in pinned:  # the tile shows "working…" while the agent works on the owner's last message (TASK-183 receipts)
        r["working"] = False
        if r["dm"] and r["owner_in"]:
            r["working"] = bool((await receipts.for_room(db, r["id"], owner_id))["working"])
    recents = sorted(
        (r for r in sec["agents"]["rows"] if r["id"] not in pinned_set),
        key=lambda r: r["last_ts"],
        reverse=True,
    )
    today = timefmt.now().date()
    groups = [
        ("Today", [r for r in recents if _local_day(r["last_ts"]) == today]),
        ("Earlier", [r for r in recents if _local_day(r["last_ts"]) != today]),
    ]

    def rest(key: str) -> list[dict[str, Any]]:
        return [r for r in sec[key]["rows"] if r["id"] not in pinned_set]

    sys_rows, a2a_rows, arch_rows = rest("system"), rest("a2a"), sec["archive"]["rows"]
    sys_unread = sum(r["unread"] for r in sys_rows)
    folds = [
        {"key": "system", "title": "System channels", "count": len(sys_rows), "rows": sys_rows,
         "badge": (f"{sys_unread} alert{'s' if sys_unread != 1 else ''}" if sys_unread else str(len(sys_rows))), "alert": bool(sys_unread)},
        {"key": "a2a", "title": "Agent-to-Agent", "count": len(a2a_rows), "rows": a2a_rows, "badge": str(len(a2a_rows)), "alert": False},
        {"key": "archive", "title": "Archived", "count": len(arch_rows), "rows": arch_rows, "badge": str(len(arch_rows)), "alert": False},
    ]  # fmt: skip
    his = await unread_for_him(db, owner_id)
    between = sum(max(0, r["unread"] - his.get(r["id"], 0)) for k in ("agents", "a2a") for r in sec[k]["rows"])  # fmt: skip
    default = pinned[0]["id"] if pinned else (recents[0]["id"] if recents else "")
    if pinned:  # the most recent pinned chat
        default = max(pinned, key=lambda r: r["last_ts"])["id"]
    chosen = open_id if open_id else default
    return {
        "pinned": pinned, "tiles": pinned[:PINNED_SHOWN] if len(pinned) <= PINNED_SHOWN else pinned[: PINNED_SHOWN - 1],
        "more": max(0, len(pinned) - (PINNED_SHOWN - 1)) if len(pinned) > PINNED_SHOWN else 0,
        "groups": groups, "folds": folds, "unread": v["unread"], "his": sum(his.values()), "between": between, "open": chosen, "default": default,
        "rows": by_id, "n_recent": len(recents),
    }  # fmt: skip


async def read_room(db: Database, owner_id: str, room: dict[str, Any], room_id: str) -> None:
    if room["i_am_member"] and room["messages"]:
        await channels.mark_room_read(
            db, room_id, owner_id, max(m["seq"] for m in room["messages"])
        )


async def pane(
    db: Database,
    owner_id: str,
    room_id: str,
    row: dict[str, Any] | None,
    mark: bool = True,
    at: str = "",
) -> dict[str, Any] | None:
    """The open conversation: the room (same dict the room page used) plus its header. None = no such room. `mark` = reading it
    clears unread (and tells the agents it was read): false when the pane is not actually shown (the phone landing shows the list)."""
    room = await channels.room_detail(db, room_id, owner_id, at)
    if room is None:
        return None
    if mark:
        await read_room(db, owner_id, room, room_id)
    pinned = room_id in await pins.pinned_ids(db, owner_id)
    return {
        "room": room,
        "title": (row or {}).get("title") or room["name"],
        "avatar": (row or {}).get("avatar") or "#",
        "dm": bool((row or {}).get("dm", room["kind"] == "dm")),
        "kind_line": (row or {}).get("kind_line") or room["kind"],
        "online": bool((row or {}).get("online")),
        "pinned": pinned,
        "archived": bool(row and (row["reason"] or row["state"] == "archived")),
    }


async def read_all(db: Database, owner_id: str) -> int:
    """Everything the owner has not read is read now, in every chat of theirs. The number of chats that had something new."""
    async with db.write() as c:
        cur = await c.execute(
            "UPDATE members SET last_read_seq = (SELECT MAX(seq) FROM messages m WHERE m.room_id = members.room_id)"
            " WHERE agent_id = ? AND last_read_seq < (SELECT MAX(seq) FROM messages m WHERE m.room_id = members.room_id)",
            (owner_id,),
        )
        return cur.rowcount
