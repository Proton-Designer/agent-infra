"""TASK-211: who a directive can be given to, arranged for the picker of the New Directive drawer.

Who is listed is the shared rule of hub/teams/assignable.py (the service enforces the same one). Then: one group per team (its lead first, everyone under the person they report to), and one for agents in no team."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents.label import owner_label
from hub.console.agents import CLOUD_KINDS
from hub.teams.assignable import assignable_agent

ONLINE_STATES = ("idle", "busy", "blocked")
FRESH_S = 120


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _online(row: dict[str, Any], now: datetime) -> bool:
    fresh = _iso(now - timedelta(seconds=FRESH_S))
    return row.get("status") in ONLINE_STATES and bool(
        row.get("connected") or (row.get("heartbeat_at") or "") > fresh
    )


def build(
    agents: list[dict[str, Any]],
    teams: list[dict[str, Any]],
    members: list[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    in_team = {m["agent_id"] for m in members if any(t["id"] == m["team_id"] for t in teams)}
    ok = {
        r["id"]: r
        for r in agents
        if assignable_agent({"revoked_at": None, "expires_at": None, **r}, r["id"] in in_team, now)
    }

    def node(aid: str, role: str = "") -> dict[str, Any]:
        r = ok[aid]
        return {
            "id": aid,
            "name": owner_label(aid, r.get("display_name")),
            "role": role,
            "queue": r.get("queue") or 0,
            "online": _online(r, now),
            "pull_only": r.get("kind") in CLOUD_KINDS,
            "children": [],
            "under": 0,
        }

    def count(n: dict[str, Any]) -> int:
        n["under"] = sum(1 + count(c) for c in n["children"])
        return n["under"]

    groups, team_rows = [], []
    for t in sorted(teams, key=lambda t: str(t["name"]).casefold()):
        mine = sorted(
            (m for m in members if m["team_id"] == t["id"] and m["agent_id"] in ok),
            key=lambda m: (m.get("position") or 0, m["agent_id"]),
        )
        titles = [m.get("role_title") or "" for m in mine]
        nodes: dict[str, dict[str, Any]] = {}
        seen: dict[str, int] = {}
        for m in mine:
            title = m.get("role_title") or ""
            if title and titles.count(title) > 1:  # Engineer, Engineer -> Engineer 1, Engineer 2
                seen[title] = seen.get(title, 0) + 1
                title = f"{title} {seen[title]}"
            nodes[m["agent_id"]] = node(m["agent_id"], title)
        lead = t.get("lead_agent_id")
        parent = {m["agent_id"]: m.get("parent_agent_id") for m in mine}

        def loops(aid: str, parent: dict[str, Any] = parent) -> bool:
            walked: set[str] = set()
            while aid in parent:
                if aid in walked:
                    return True
                walked.add(aid)
                aid = parent[aid] or ""
            return False

        roots: list[dict[str, Any]] = []
        for aid, n in nodes.items():
            boss = parent.get(aid)
            if aid == lead:
                roots.insert(0, n)
            elif boss in nodes and boss != aid and not loops(aid):
                nodes[boss]["children"].append(n)
            elif lead in nodes:
                nodes[lead]["children"].append(n)  # its boss is not listed: shown under the lead
            else:
                roots.append(n)
        for n in roots:
            count(n)
        if roots:
            groups.append({"id": t["id"], "name": t["name"], "members": roots})
        head = nodes.get(lead or "")
        team_rows.append(
            {
                "id": t["id"],
                "name": t["name"],
                "lead": head["name"] if head else "",
                "queue": head["queue"] if head else 0,
                "online": bool(head and head["online"]),
                "size": len(nodes),
            }
        )
    loose = sorted(
        (node(aid) for aid in ok if aid not in in_team),
        key=lambda n: (str(n["name"]).casefold(), n["id"]),
    )
    return {"groups": groups, "loose": loose, "team_rows": team_rows}
