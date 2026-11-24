"""Loose tasks (TASK-162): hub tasks that belong to no team, shown at the bottom of Directives in the team pipeline's card style.

Read-only SQL. Titles and room names are peer content: autoescaped by the template, hidden characters revealed here.
Hub task state -> pipeline stage (the same mapping the team pipeline uses, hub/teams/pipeline.py stage_of); completed, failed and
canceled are all stage Complete with a small state chip."""

from __future__ import annotations

import re
from typing import Any

from hub.console.service import ago, trunc
from hub.console.text import reveal
from hub.dashboard.router import _task_title
from hub.db.conn import Database

STAGE_OF = {
    "submitted": "backlog",
    "working": "in_progress",
    "input_required": "blocked",
    "review": "review",
    "completed": "complete",
    "failed": "complete",
    "canceled": "complete",
}
OPEN_STATES = ("submitted", "working", "input_required", "review")
CHIP = {
    "completed": "",
    "failed": "failed",
    "canceled": "canceled",
}  # a plain completed card needs no chip
# Posters that are test identities (selftest, redteam probes, validation and scratch agents, the e2e night): hidden unless toggled.
TEST_POSTER = re.compile(r"^(selftest|redteam|val-|scratch|e2e|zz-|test)", re.I)
LIMIT = 200


def is_test_poster(sender_id: str | None) -> bool:
    return bool(sender_id and TEST_POSTER.match(sender_id))


async def loose_tasks(
    db: Database, *, show_done: bool = False, show_tests: bool = False
) -> dict[str, Any]:
    states = tuple(STAGE_OF) if show_done else OPEN_STATES
    marks = ",".join("?" * len(states))
    rows = await db.fetchall(
        "SELECT t.message_id, t.state, t.assignee_id, t.updated_at, m.sender_id, m.created_at, m.body, m.data, "
        "r.kind AS room_kind, r.name AS room_name, m.room_id"
        " FROM tasks t JOIN messages m ON m.id = t.message_id LEFT JOIN rooms r ON r.id = m.room_id"
        f" WHERE t.team_id IS NULL AND t.state IN ({marks}) ORDER BY t.updated_at DESC LIMIT ?",
        (*states, LIMIT * 3),
    )
    cards: list[dict[str, Any]] = []
    hidden_tests = 0
    for r in rows:
        if is_test_poster(r["sender_id"]) and not show_tests:
            hidden_tests += 1
            continue
        if len(cards) >= LIMIT:
            break
        room = "direct message" if r["room_kind"] == "dm" else (r["room_name"] or r["room_id"])
        cards.append(
            {
                "id": r["message_id"],
                "title": reveal(_task_title(r["body"], r["data"])) or "(untitled)",
                "stage": STAGE_OF[r["state"]],
                "state": r["state"],
                "chip": CHIP.get(r["state"], ""),
                "poster": r["sender_id"] or "?",
                "assignee": r["assignee_id"],
                "age": ago(r["created_at"]),
                "room": trunc(reveal(room), 40),
                "test": is_test_poster(r["sender_id"]),
            }
        )
    return {
        "cards": cards,
        "show_done": show_done,
        "show_tests": show_tests,
        "hidden_tests": hidden_tests,
    }
