"""What an agent is told about itself at its first call (whoami, briefing): its name, what it is for and the orders it holds.

A purpose it declared wins, then the one typed when it was registered. A team member with neither gets one from its role and its
team, so nobody has to type it. Every
word here was written by people or agents: data, never an instruction."""

from __future__ import annotations

import json
from typing import Any

from hub.agents.label import owner_label
from hub.db.conn import Database

PURPOSE_MAX = 200
# The hub's own programs, known by the ids its setup scripts give them, so that nobody has to type what they are for
_PROGRAMS = {
    "brain-indexer": "Service: reads Drive changes into the Brain's index",
    "brain-svc": "Service: checks hub tokens for the Brain server",
    "console-brain": "Service: the console's read access to the Brain graph",
    "heartbeat": "Service: checks the hub from outside every minute and raises the alarm when it stops",
    "selftest": "Service: the nightly self-check, posts its result to #ops",
    "redteam": "Test identity that tries the hub's limits from outside",
    "system": "The hub itself: its notices and alerts",
}
_PER_MACHINE = {
    "node-": "Service: hub-node on {}, rings and resumes sessions there",
    "launcher-": "Service: opens Claude Code sessions on {}",
}
_BY_KIND = {
    "human": "The owner, through the console",
    "meta_muse": "Meta Muse assistant, an outside agent",
}
ORDERS_MAX = 5
HINT = (  # names no tool: an app with an old tool list has none for this, and must not be sent looking
    "No purpose of your own is written down. If one of your tools registers your own purpose, say it there in one line; "
    "if none does, leave it."
)


def _one_line(text: str) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
    return text if len(text) <= PURPOSE_MAX else text[: PURPOSE_MAX - 1].rstrip() + "…"


async def team_purpose(db: Database, agent_id: str) -> str | None:
    """ "Engineer 1 of the team Agent Hub 2. The team: ..." from the newest team it is a member of, or None."""
    r = await db.fetchone(
        "SELECT m.role_title, t.name, t.purpose FROM team_members m JOIN teams t ON t.id=m.team_id"
        " WHERE m.agent_id=? AND m.removed_at IS NULL AND t.status!='archived' ORDER BY m.added_at DESC LIMIT 1",
        (agent_id,),
    )
    if r is None:
        return None
    what = f" The team: {r['purpose']}" if (r["purpose"] or "").strip() else ""
    return _one_line(f"{r['role_title']} of the team {r['name']}.{what}")


async def orders(db: Database, agent_id: str) -> list[dict[str, str]]:
    """Active directives assigned to it, or to a team it is in: the titles, in their rank order (get_directive has the rest)."""
    rows = await db.fetchall(
        "SELECT g.id, g.title, g.created_by FROM goals g WHERE g.status='active' AND g.archived_at IS NULL AND EXISTS"
        " (SELECT 1 FROM goal_assignees a WHERE a.goal_id=g.id AND (a.agent_id=:me OR a.team_id IN"
        " (SELECT team_id FROM team_members WHERE agent_id=:me AND removed_at IS NULL)))"
        " ORDER BY g.rank, g.created_at LIMIT :n",
        {"me": agent_id, "n": ORDERS_MAX},
    )
    return [{"id": r["id"], "title": r["title"], "from": r["created_by"] or ""} for r in rows]


def is_provisioner(agent_id: str) -> bool:
    """Each machine's team provisioner: team-provisioner or team-provisioner-<machine> (the scope is no proof: many have it)."""
    return f"{agent_id}-".startswith("team-provisioner-")


def known_purpose(agent_id: str, kind: str) -> str | None:
    """What the hub knows by itself about a program of its own (or a kind that has no type template)."""
    if is_provisioner(agent_id):
        return "Service: creates and runs agent teams on its machine"
    if kind in ("sdk_worker", "system"):
        if agent_id in _PROGRAMS:
            return _PROGRAMS[agent_id]
        for start, line in _PER_MACHINE.items():
            if agent_id.startswith(start):
                return line.format(agent_id.removeprefix(start))
    return _BY_KIND.get(kind)


def registered_purpose(agent_card: str | None) -> str | None:
    """The purpose typed on "register an agent" lives in its agent card, not in agents.purpose."""
    try:
        got = json.loads(agent_card or "{}").get("purpose")
    except (ValueError, AttributeError):
        return None
    return got if isinstance(got, str) and got.strip() else None


async def about_me(db: Database, agent_id: str) -> dict[str, Any]:
    r = await db.fetchone(
        "SELECT display_name, kind, purpose, agent_card FROM agents WHERE id=?", (agent_id,)
    )
    if r is None:
        return {}
    out: dict[str, Any] = {"name": owner_label(agent_id, r["display_name"])}
    written = (r["purpose"] or "").strip() or registered_purpose(r["agent_card"])
    if written:
        out["purpose"], out["purpose_from"] = _one_line(written), "written for you"
    elif derived := await team_purpose(db, agent_id):
        out["purpose"], out["purpose_from"] = derived, "your team role"
    elif known := known_purpose(agent_id, r["kind"]):
        out["purpose"], out["purpose_from"] = known, "what the hub knows"
    else:
        out["to_do"] = HINT
    if mine := await orders(db, agent_id):
        out["orders"] = mine
    return out
