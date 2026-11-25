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
# TASK-189: and test TASKS by what they say or where they live: red-team canaries (posted by ayman to a worker), the phase-3 demo,
# validation and selftest round-trip tasks, anything in #selftest or in an archived room (the old #work-queue).
TEST_TITLE = re.compile(
    r"red-?team canary|phase[- ]?3 demo|validation task|selftest (?:task|round)|round[- ]trip", re.I
)
TEST_ROOM = re.compile(r"^#?selftest", re.I)
LIMIT = 600
DONE_SHOWN = 100
OPEN_STAGES = ("backlog", "in_progress", "blocked", "review")
LABEL = {
    "backlog": "Open",
    "in_progress": "In progress",
    "blocked": "Blocked",
    "review": "Review",
    "complete": "Done",
}
VIEWS = ("list", "board")


def is_test_poster(sender_id: str | None) -> bool:
    return bool(sender_id and TEST_POSTER.match(sender_id))


def is_test_task(
    sender_id: str | None, title: str, room_name: str | None, room_archived: bool = False
) -> bool:
    return bool(
        is_test_poster(sender_id)
        or TEST_TITLE.search(title or "")
        or (room_name and TEST_ROOM.match(room_name))
        or room_archived
    )


def _row(r: Any) -> dict[str, Any]:
    title = reveal(_task_title(r["body"], r["data"])) or "(untitled)"
    room = "direct message" if r["room_kind"] == "dm" else (r["room_name"] or r["room_id"])
    return {
        "id": r["message_id"],
        "title": title,
        "stage": STAGE_OF[r["state"]],
        "state": r["state"],
        "chip": CHIP.get(r["state"], ""),
        "poster": r["sender_id"] or "?",
        "assignee": r["assignee_id"],
        "age": ago(r["updated_at"]),
        "created": ago(r["created_at"]),
        "room": trunc(reveal(room), 40),
        "test": is_test_task(r["sender_id"], title, r["room_name"], bool(r["room_archived"])),
    }


_SELECT = (
    "SELECT t.message_id, t.state, t.assignee_id, t.updated_at, m.sender_id, m.created_at, m.body, m.data,"
    " r.kind AS room_kind, r.name AS room_name, m.room_id, r.archived_at IS NOT NULL AS room_archived"
    " FROM tasks t JOIN messages m ON m.id = t.message_id LEFT JOIN rooms r ON r.id = m.room_id"
)


async def loose_tasks(
    db: Database, *, stage: str = "", show_tests: bool = False, view: str = "list"
) -> dict[str, Any]:
    """Everything the Loose tasks list needs: per-stage counts (test tasks excluded unless shown), the open rows (newest first,
    filtered by `stage` when it is one of the open stages), the folded Done rows, and how many test tasks are hidden."""
    rows = await db.fetchall(
        _SELECT + " WHERE t.team_id IS NULL ORDER BY t.updated_at DESC LIMIT ?", (LIMIT,)
    )
    cards = [_row(r) for r in rows]
    hidden = sum(1 for c in cards if c["test"] and not show_tests)
    cards = [c for c in cards if show_tests or not c["test"]]
    counts = {st: sum(1 for c in cards if c["stage"] == st) for st in LABEL}
    stage = stage if stage in LABEL else ""
    open_rows = [c for c in cards if c["stage"] in OPEN_STAGES and stage in ("", c["stage"])]
    done = [c for c in cards if c["stage"] == "complete"]
    return {
        "view": view if view in VIEWS else "list",
        "stage": stage,
        "show_tests": show_tests,
        "hidden_tests": hidden,
        "counts": counts,
        "n_open": sum(counts[s] for s in OPEN_STAGES),
        "open": open_rows,
        "done": done[:DONE_SHOWN],
        "done_more": max(0, len(done) - DONE_SHOWN),
        "cards": cards,
        "labels": LABEL,
        "chips": [(st, LABEL[st], counts[st]) for st in (*OPEN_STAGES, "complete")],
    }


async def loose_task(db: Database, task_id: str) -> dict[str, Any] | None:
    """One loose task for the drawer (read-only). The spec is peer text: shown autoescaped, truncated."""
    r = await db.fetchone(_SELECT + " WHERE t.team_id IS NULL AND t.message_id = ?", (task_id,))
    if r is None:
        return None
    return {
        **_row(r),
        "spec": trunc(reveal(str(r["body"])), 4000),
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
    }
