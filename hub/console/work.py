"""Work page read model (docs/70-control-center.md §3, CC-4): goals with a kanban per goal, plus an Unfiled column set.
Read-only SQL; task titles are peer content (escaped by the templates, hidden characters revealed here)."""

from __future__ import annotations

import json
from typing import Any

from hub.agents import service as agents
from hub.console.service import ago, trunc
from hub.console.text import reveal
from hub.dashboard.router import _task_title
from hub.db.conn import Database

COLUMNS = ("submitted", "working", "input_required", "completed", "failed")
DONE_COLUMNS = ("completed", "failed")
SHOW_STATUSES = {"active": ("active", "paused"), "all": ("active", "paused", "done", "dropped")}
ACTIVE_LIMIT, DONE_LIMIT, TASK_FETCH = 40, 8, 600
GOAL_STATUSES = ("active", "paused", "done", "dropped")
# (button label, target state) per task state: the hub's own TRANSITIONS (delivery/tasks.py); submitted -> working is the claim
ACTIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "submitted": (("Claim", "working"), ("Cancel", "canceled")),
    "working": (
        ("Needs input", "input_required"),
        ("Complete", "completed"),
        ("Fail", "failed"),
        ("Cancel", "canceled"),
    ),
    "input_required": (("Resume", "working"), ("Fail", "failed"), ("Cancel", "canceled")),
}


class Filters:
    def __init__(
        self,
        goal: str = "",
        agent: str = "",
        state: str = "",
        device: str = "",
        show: str = "active",
    ) -> None:
        self.goal, self.agent, self.device = goal[:64], agent[:64], device[:64]
        self.state = state if state in COLUMNS else ""
        self.show = show if show in SHOW_STATUSES else "active"

    def query(self) -> str:
        from urllib.parse import urlencode

        return urlencode(
            {
                k: v
                for k, v in (
                    ("goal", self.goal),
                    ("agent", self.agent),
                    ("state", self.state),
                    ("device", self.device),
                    ("show", self.show if self.show != "active" else ""),
                )
                if v
            }
        )


def _device(machine: str | None, assignee: str | None) -> str:
    return machine or ("Slack" if assignee == "spectre" else "")


async def work_view(db: Database, f: Filters) -> dict[str, Any]:
    marks = ",".join("?" * len(SHOW_STATUSES[f.show]))
    goal_rows = await db.fetchall(
        f"SELECT * FROM goals WHERE status IN ({marks}) ORDER BY (status='active') DESC, created_at DESC LIMIT 50",
        SHOW_STATUSES[f.show],
    )
    where, args = ["t.state != 'canceled'"], []
    if f.agent:
        where.append("t.assignee_id = ?")
        args.append(f.agent)
    if f.state:
        where.append("t.state = ?")
        args.append(f.state)
    rows = await db.fetchall(
        "SELECT t.message_id, t.state, t.assignee_id, t.updated_at, t.goal_id, m.body, m.data, a.machine"
        " FROM tasks t JOIN messages m ON m.id = t.message_id LEFT JOIN agents a ON a.id = t.assignee_id"
        f" WHERE {' AND '.join(where)} ORDER BY t.updated_at DESC LIMIT ?",
        (*args, TASK_FETCH),
    )
    by: dict[str | None, dict[str, list[dict[str, Any]]]] = {}
    counts: dict[
        str | None, list[int]
    ] = {}  # [done, total] over ALL non-canceled tasks of the goal (filters off)
    for r in rows:
        if f.device and _device(r["machine"], r["assignee_id"]) != f.device:
            continue
        card = {
            "id": r["message_id"], "title": reveal(_task_title(r["body"], r["data"])),
            "assignee": r["assignee_id"], "device": _device(r["machine"], r["assignee_id"]),
            "ago": ago(r["updated_at"]), "state": r["state"], "goal_id": r["goal_id"],
            "actions": ACTIONS.get(r["state"], ()),
        }  # fmt: skip
        by.setdefault(r["goal_id"], {c: [] for c in COLUMNS})[r["state"]].append(card)
    for g in await db.fetchall(
        "SELECT goal_id, SUM(state='completed') AS done, COUNT(*) AS total FROM tasks WHERE state != 'canceled' GROUP BY goal_id"
    ):
        counts[g["goal_id"]] = [int(g["done"] or 0), int(g["total"])]

    def columns(goal_id: str | None) -> list[tuple[str, list[dict[str, Any]], int]]:
        cols = by.get(goal_id, {c: [] for c in COLUMNS})
        out = []
        for c in COLUMNS:
            cards = cols[c]
            lim = DONE_LIMIT if c in DONE_COLUMNS else ACTIVE_LIMIT
            out.append((c, cards[:lim], max(0, len(cards) - lim)))
        return out

    goals = []
    for g in goal_rows:
        if f.goal and f.goal not in ("none", g["id"]):
            continue
        done, total = counts.get(g["id"], [0, 0])
        goals.append({
            "id": g["id"], "title": reveal(g["title"]), "why": trunc(g["why"] or "", 280),
            "owner": g["owner_id"], "status": g["status"], "target": g["target_date"],
            "refs": len(json.loads(g["brain_refs"] or "[]")), "done": done, "total": total,
            "columns": columns(g["id"]),
        })  # fmt: skip
    unfiled = None
    if f.goal in ("", "none"):
        done, total = counts.get(None, [0, 0])
        unfiled = {"columns": columns(None), "total": total}
    idle = [
        {"id": a["id"], "machine": a["machine"]}
        for a in await agents.list_agents(db)
        if a["presence"]["status"] == "idle"
        and a["id"] != "ayman"
        and a["kind"] not in ("system", "human")
    ]
    people = await db.fetchall(
        "SELECT DISTINCT assignee_id FROM tasks WHERE assignee_id IS NOT NULL ORDER BY 1"
    )
    devices = await db.fetchall(
        "SELECT DISTINCT machine FROM agents WHERE machine IS NOT NULL ORDER BY 1"
    )
    all_goals = await db.fetchall(
        "SELECT id, title FROM goals WHERE status IN ('active','paused') ORDER BY created_at DESC LIMIT 100"
    )
    my_rooms = await db.fetchall(
        "SELECT r.id, COALESCE(r.name, r.id) AS name FROM rooms r JOIN members m ON m.room_id = r.id AND m.agent_id = 'ayman'"
        " WHERE r.archived_at IS NULL AND r.kind != 'dm' ORDER BY name"
    )
    return {
        "goals": goals, "unfiled": unfiled, "idle": idle, "filters": f, "query": f.query(),
        "agents": [r["assignee_id"] for r in people], "assignable": [a["id"] for a in idle], "devices": [r["machine"] for r in devices],
        "goal_options": [{"id": g["id"], "title": reveal(g["title"])} for g in all_goals],
        "rooms": [{"id": r["id"], "name": reveal(r["name"])} for r in my_rooms], "columns": COLUMNS, "statuses": GOAL_STATUSES,
    }  # fmt: skip
