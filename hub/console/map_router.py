"""The live map at the top of Home (item 12): who is there, and what went between whom in the last minutes. Names and counts only,
never a word of a message. Drawn by hub/dashboard/static/home-map.js on the device that looks at it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from hub.auth.deps import AuthContext, get_db
from hub.console import service as svc
from hub.console.compress import Compressed
from hub.console.home import is_test
from hub.console.home_next_router import _on, _reader
from hub.console.text import clean
from hub.db.conn import Database
from hub.items.store import iso

AGENTS_MAX, TEAMS_MAX, WAYS_MAX = 40, 24, 60
RECENT = timedelta(minutes=10)
router = APIRouter(
    prefix="/dashboard/home-next",
    tags=["console"],
    include_in_schema=False,
    route_class=Compressed,
    dependencies=[Depends(_on)],
)


async def live_map(db: Database, now: datetime) -> dict[str, Any]:
    online = {a["id"] for a in await svc.online_agents(db)}
    busy = {
        r["assignee_id"]
        for r in await db.fetchall(
            "SELECT DISTINCT assignee_id FROM tasks WHERE state='working' AND assignee_id IS NOT NULL"
        )
    }

    def state(agent: str) -> str:
        return "off" if agent not in online else "busy" if agent in busy else "on"

    members: dict[str, list[dict[str, str]]] = {}
    in_team: dict[str, str] = {}
    for r in await db.fetchall(
        "SELECT m.team_id, m.agent_id FROM team_members m JOIN teams t ON t.id=m.team_id JOIN agents a ON a.id=m.agent_id"
        " WHERE m.removed_at IS NULL AND a.revoked_at IS NULL AND t.status!='archived' ORDER BY m.position, m.agent_id"
    ):
        members.setdefault(r["team_id"], []).append({"id": r["agent_id"], "state": state(r["agent_id"])})  # fmt: skip
        in_team[r["agent_id"]] = r["team_id"]
    teams, rooms = [], {}
    for r in await db.fetchall(
        "SELECT id, name, status, room_id FROM teams WHERE status!='archived' ORDER BY status!='running', name LIMIT ?",
        (TEAMS_MAX,),
    ):
        rooms[r["room_id"]] = r["id"]
        teams.append(
            {
                "id": r["id"], "name": clean(r["name"], 40), "status": r["status"], "href": "/dashboard/agents/teams/" + quote(r["id"]),
                "members": members.get(r["id"], [])[:12],
            }
        )  # fmt: skip
    alone = [a for a in sorted(online) if a not in in_team and not is_test(a)][:AGENTS_MAX]
    agents = [{"id": a, "name": clean(a, 40), "state": state(a), "href": "/dashboard/dm/" + quote(a)} for a in alone]  # fmt: skip

    def node(agent: str) -> str:
        return f"team:{in_team[agent]}" if agent in in_team else f"agent:{agent}" if agent in alone else "hub"  # fmt: skip

    ways: dict[tuple[str, str], int] = {}
    for r in await db.fetchall(
        "SELECT m.sender_id, m.room_id, COUNT(*) AS n, (SELECT x.agent_id FROM members x JOIN rooms o ON o.id=x.room_id"
        " WHERE o.kind='dm' AND x.room_id=m.room_id AND x.agent_id!=m.sender_id LIMIT 1) AS other"
        " FROM messages m WHERE m.seq > (SELECT MAX(seq) FROM messages) - 5000 AND m.created_at >= ? GROUP BY 1, 2 ORDER BY n DESC LIMIT ?",
        (iso(now - RECENT), WAYS_MAX),
    ):
        to = f"team:{rooms[r['room_id']]}" if r["room_id"] in rooms else node(r["other"]) if r["other"] else "hub"  # fmt: skip
        way = (node(r["sender_id"]), to)
        if way[0] != way[1]:
            ways[way] = ways.get(way, 0) + r["n"]
    return {
        "teams": teams,
        "agents": agents,
        "ways": [{"from": a, "to": b, "n": n} for (a, b), n in ways.items()],
        "online": len(online),
        "busy": len(busy & online),
        "messages": sum(ways.values()),
    }


@router.get("/map.json")
async def map_data(request: Request, ctx: AuthContext = Depends(_reader)) -> JSONResponse:
    got = await live_map(get_db(request), datetime.now(UTC))
    return JSONResponse(got, headers={"Cache-Control": "no-store"})
