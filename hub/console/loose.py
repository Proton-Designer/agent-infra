"""The Tasks pipeline at the bottom of Directives: every team's tasks plus the tasks of no team (ALL-TASKS-STACKS; was TASK-162's
"loose tasks", whose names the routes and CSS keep).

Read-only SQL. Titles and room names are peer content: autoescaped by the template, hidden characters revealed here.
Hub task state -> pipeline stage is the team pipeline's mapping (hub/teams/pipeline.py stage_of) for a team's task, STAGE_OF for a task
of no team; completed, failed and canceled are all stage Complete with a small state chip. Tasks of archived teams are left out."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hub.agents import service as agents
from hub.agents import services
from hub.console import timefmt
from hub.console.service import ago, trunc
from hub.console.text import reveal
from hub.dashboard.router import _task_title
from hub.db.conn import Database
from hub.teams import cardtruth, derive, ledger
from hub.teams.pipeline import moves, stage_of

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
# Anchored to the exact formats the tools write (scripts/redteam-spectre.py, demo_phase3.py, selftest_task.py), never a substring: a real
# task such as "Review selftest task design" or "Phase 3 demo script review" must stay visible.
TEST_TITLE = re.compile(
    r"^(?:red-team canary \d+|phase 3 demo PHASE3-[0-9A-F]+|selftest task SELFTEST-[0-9A-F]+|validation task\b.*)$",
    re.I,
)
TEST_ROOM = re.compile(r"^#?selftest$", re.I)  # exactly the hidden room, not "selftest-lab"
TERMINAL_STATES = ("completed", "failed", "canceled")
DONE_FETCH = 2000  # finished tasks read for the Done count and list; open tasks are never capped
DONE_SHOWN = 100
STALE_S = 24 * 3600  # "untouched 24 h+": what the board folds away
COLUMN_SHOWN = 30  # cards drawn per column, per stack and per stale fold; the list has everything
VISIT_GAP_S = 600  # a page load this long after the last one is a new visit
DONE_CARDS = 3  # the board's Done column: the latest few and the counts; the list has the rest
FOLDS = (
    "backlog",
    "in_progress",
    "review",
)  # TASK-CARDS-A: only these stack and fold; blocked work and Done never hide
# "CODE: title" -> the code is a small tag and the readable title comes first
CODE = re.compile(r"^([A-Z][A-Z0-9]*(?:[- ][A-Z0-9]+){0,3})\s*:\s+(\S.*)$", re.S)
AVATARS = ("violet", "pink", "teal", "amber", "blue", "green")
NO_TEAM = "none"  # the group of tasks with no team and nobody on them
AGENT_GROUP = "agent:"  # a task of no team belongs to its assignee's group
NO_PROJECT = "none"  # the project filter's value for tasks of no project
OWNER_ID = "ayman"
OPEN_STAGES = ("backlog", "in_progress", "blocked", "review")
LABEL = {
    "backlog": "Open",
    "in_progress": "In progress",
    "blocked": "Blocked",
    "review": "Review",
    "complete": "Done",
}
VIEWS = ("board", "list")  # "board" is shown as Pipeline and is the default (UI-POLISH)


def is_test_poster(sender_id: str | None) -> bool:
    return bool(sender_id and TEST_POSTER.match(sender_id))


def is_test_task(
    sender_id: str | None,
    title: str,
    room_name: str | None,
    room_archived: bool = False,
    terminal: bool = False,
) -> bool:
    """A test identity's task is a test task in any state. The title / room / archived-room heuristics may only hide a FINISHED task:
    an open task (a real one nobody claimed in the old #work-queue, say) is never hidden by a guess about what it looks like."""
    if is_test_poster(sender_id):
        return True
    return terminal and bool(
        TEST_TITLE.match(title or "") or (room_name and TEST_ROOM.match(room_name)) or room_archived
    )


def initials(agent_id: str | None) -> str:
    """Two letters for an assignee: E2 for an engineer, LD for a lead, "–" for nobody."""
    if not agent_id:
        return "\u2013"
    # cc-<machine>-<project>-…: the project is often "dev" for every one of them, the machine tells them apart
    if m := re.match(r"cc-([A-Za-z0-9]{2})", agent_id):
        return m[1].upper()
    if m := re.search(r"eng(?:ineer)?-?(\d{1,2})$", agent_id):
        return f"E{m[1]}"
    if re.search(r"(?:^|-)lead(?:-\d+)?$", agent_id):
        return "LD"
    return re.sub(r"[^A-Za-z0-9]", "", agent_id.rsplit("-", 1)[-1])[:2].upper() or "?"


def split_code(title: str) -> tuple[str, str]:
    """("CODE", "Readable title") of a "CODE: readable title" card, else ("", title)."""
    m = CODE.match(title)
    if m is None or len(m[1]) > 28:
        return "", title
    return m[1], m[2][:1].upper() + m[2][1:]


def changes_asked(note: str) -> bool:
    """Is the card's newest note a review verdict asking for changes?"""
    note = note.lstrip()
    if note.startswith("CHANGES:"):  # a verdict given on the card, whatever it goes on to say
        return True
    # a hand-written one: not once the same note speaks of the APPROVE
    asked = note.startswith("CHANGES") or "CHANGES on " in note
    return asked and not re.search(r"\bAPPROVE\b", note)


def _days_since(stamp: str | None) -> int:
    try:
        then = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return 0
    if then.tzinfo is None:
        then = then.replace(tzinfo=UTC)
    return max(0, int((datetime.now(UTC) - then).total_seconds() // 86400))


def _row(r: Any) -> dict[str, Any]:
    title = reveal(r["title"] or _task_title(r["body"], r["data"])) or "(untitled)"
    room = "direct message" if r["room_kind"] == "dm" else (r["room_name"] or r["room_id"])
    code, name = split_code(title)
    who = r["assignee_id"]
    done = r["state"] in TERMINAL_STATES
    # WORK-PROJECTS: one group each: its team, else its assignee
    if r["team_id"]:
        group, group_name, color = (
            r["team_id"],
            reveal(r["team_name"] or ""),
            r["team_color"] or "slate",
        )
    elif who:
        group = AGENT_GROUP + who
        group_name = "Ayman" if who == OWNER_ID else who
        color = AVATARS[sum(map(ord, who)) % len(AVATARS)]
    else:
        group, group_name, color = NO_TEAM, "No team", "slate"
    return {
        "id": r["message_id"],
        "title": title,
        "code": code,
        "name": name,
        "initials": initials(who),
        "avatar": AVATARS[sum(map(ord, who)) % len(AVATARS)] if who else "slate",
        "needs_you": bool(r["waits_on_you"])
        and not done,  # CARD-TRUTH C5: blocked on him, or his own card up for review
        "waiting_days": _days_since(r["wait_since"]) if r["waits_on_you"] and not done else 0,
        "changes": changes_asked(str(r["note"] or "")) and not done,
        "stage": stage_of(r["state"], bool(r["blocked"])) if r["team_id"] else STAGE_OF[r["state"]],
        "team": group,
        "team_name": group_name or "No team",
        "color": color,
        "project_id": r["goal_id"] or NO_PROJECT,
        "project": trunc(reveal(r["project"] or ""), 80),
        "due": r["due_at"] or "",
        "team_id": r["team_id"] or "",
        "moves": "",
        "updated_at": r["updated_at"],
        "state": r["state"],
        "chip": CHIP.get(r["state"], ""),
        "poster": r["sender_id"] or "?",
        "assignee": r["assignee_id"],
        "age": ago(r["updated_at"]),
        "created": ago(r["created_at"]),
        "room": trunc(reveal(room), 40),
        "test": is_test_task(
            r["sender_id"],
            title,
            r["room_name"],
            bool(r["room_archived"]),
            r["state"] in TERMINAL_STATES,
        ),
    }


_SELECT = (
    "SELECT t.message_id, t.state, t.assignee_id, t.updated_at, t.title, t.team_id, t.result_ref, m.sender_id, m.created_at, m.body, m.data,"
    " r.kind AS room_kind, r.name AS room_name, m.room_id, r.archived_at IS NOT NULL AS room_archived,"
    " tm.name AS team_name, tm.color AS team_color, t.goal_id, g.title AS project, t.due_at,"
    " EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id = t.message_id AND b.resolved_at IS NULL) AS blocked,"
    " (EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id = t.message_id AND b.resolved_at IS NULL AND b.on_kind = 'owner')"
    "  OR (t.state = 'review' AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id = t.message_id AND b.resolved_at IS NULL)"
    "   AND EXISTS (SELECT 1 FROM agents o WHERE o.id = m.sender_id AND o.trust_tier = 'owner'))) AS waits_on_you,"
    " COALESCE((SELECT MIN(b.created_at) FROM task_blockers b WHERE b.task_id = t.message_id AND b.resolved_at IS NULL"
    "  AND b.on_kind = 'owner'), t.updated_at) AS wait_since,"
    " (SELECT json_extract(u.data, '$.note') FROM messages u WHERE u.thread_root = t.message_id AND u.kind = 'task_update'"
    "  ORDER BY u.seq DESC LIMIT 1) AS note"
    " FROM tasks t JOIN messages m ON m.id = t.message_id LEFT JOIN rooms r ON r.id = m.room_id"
    " LEFT JOIN teams tm ON tm.id = t.team_id LEFT JOIN goals g ON g.id = t.goal_id"
)
_LIVE = "(t.team_id IS NULL OR tm.status != 'archived')"


def column(cards: list[dict[str, Any]], stage: str, cutoff: str, fold: bool) -> dict[str, Any]:
    """One board column, newest first. In Open, In progress and Review a team with 2+ fresh cards is one deck at its newest card's
    place and the cards untouched since `cutoff` are set aside in `stale` (when folding). Blocked cards are always drawn in full;
    Done shows the latest few."""
    mine = [c for c in cards if c["stage"] == stage]
    if stage == "complete":
        mine = mine[:DONE_CARDS]
    folds = stage in FOLDS
    # CARD-TRUTH C5: a card waiting on Ayman is not forgotten, he is the one it waits for: never folded as "untouched" (it says how long)
    old = {
        c["id"] for c in mine if fold and folds and c["updated_at"] < cutoff and not c["needs_you"]
    }
    groups: dict[str, list[dict[str, Any]]] = {}
    for c in mine:
        if c["id"] not in old:
            groups.setdefault(c["team"] if folds else c["id"], []).append(c)
    items = [
        {"team": xs[0]["team"], "name": xs[0]["team_name"], "color": xs[0]["color"], "cards": xs}
        for xs in groups.values()
    ]
    return {"stage": stage, "items": items[:COLUMN_SHOWN], "stale": [c for c in mine if c["id"] in old],
            "more": sum(len(i["cards"]) for i in items[COLUMN_SHOWN:])}  # fmt: skip


async def visit(db: Database, who: str, at: datetime | None = None) -> None:
    """The Tasks page was loaded. A load VISIT_GAP_S or more after the one before starts a new visit: "new" is then measured from
    that earlier load. Reloads and live refreshes keep the same starting point."""
    at = at or datetime.now(UTC)
    gap = at - timedelta(seconds=VISIT_GAP_S)
    async with db.write() as c:
        await c.execute(
            "INSERT INTO page_visits(agent_id, page, seen_at) VALUES (?, 'tasks', ?)"
            " ON CONFLICT(agent_id, page) DO UPDATE SET"
            " since=CASE WHEN seen_at <= ? THEN seen_at ELSE since END, seen_at=excluded.seen_at",
            (who, _stamp(at), _stamp(gap)),
        )


async def new_since(db: Database, who: str) -> str:
    """ "" until there has been an earlier visit: nothing is then marked."""
    r = await db.fetchone("SELECT since FROM page_visits WHERE agent_id=? AND page='tasks'", (who,))
    return (r["since"] or "") if r else ""


def _stamp(at: datetime) -> str:
    """As tasks.updated_at is stored."""
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def open_projects(db: Database) -> list[dict[str, Any]]:
    """The projects a task can be filed under or filtered by: the same rows the Work page shows as projects."""
    rows = await db.fetchall(
        "SELECT id, title FROM goals g WHERE archived_at IS NULL AND status IN ('active','paused') AND (team_id IS NOT NULL"
        " OR definition_of_done IS NOT NULL OR EXISTS (SELECT 1 FROM goal_assignees x WHERE x.goal_id=g.id))"
        " ORDER BY rank, created_at DESC LIMIT 100"
    )
    return [{"id": r["id"], "name": trunc(reveal(r["title"]), 80)} for r in rows]


async def loose_tasks(
    db: Database,
    *,
    stage: str = "",
    show_tests: bool = False,
    view: str = "list",
    team: str = "",
    fold: bool = True,
    since: str = "",
    older: bool = False,
    project: str = "",
) -> dict[str, Any]:
    """Everything the Tasks section needs: the team chips with their open counts, per-stage counts (test tasks excluded unless
    shown), the open rows (newest first, filtered by `stage` when it is one of the stages), the folded Done rows, the board's columns,
    and how many test tasks are hidden. `team` is a group: a team id, "agent:<id>" or "none"; anything else means everyone. `project` is
    a goal id or "none" (no project). Finished tasks leave after cardtruth.DONE_DAYS; `older` brings them back."""
    open_marks, done_marks = ",".join("?" * len(OPEN_STATES)), ",".join("?" * len(TERMINAL_STATES))
    # open tasks are read without a cap (an old untouched one must never fall off the list or the chip counts); only finished ones are capped
    rows = await db.fetchall(
        _SELECT + f" WHERE {_LIVE} AND t.state IN ({open_marks}) ORDER BY t.updated_at DESC",  # noqa: S608
        OPEN_STATES,
    )
    rows += await db.fetchall(
        _SELECT
        + f" WHERE {_LIVE} AND t.state IN ({done_marks}) AND t.updated_at >= ? ORDER BY t.updated_at DESC LIMIT ?",  # noqa: S608
        (*TERMINAL_STATES, "" if older else cardtruth.done_cut(), DONE_FETCH),
    )
    every = [_row(r) for r in rows]
    above = await derive.parents(db) if derive.ON else set()
    for c in (
        every
    ):  # where the team's pipeline rules let it be dragged; a task of no team is not moved by them
        if c["team_id"]:
            c["moves"] = ",".join(moves(c, parent=c["id"] in above))
    for c in every:  # "new": moved, noted or created since the visit before this one
        c["new"] = bool(since) and c["updated_at"] > since
    projects = await open_projects(db)
    listed = {p["id"] for p in projects} | {NO_PROJECT}
    for c in every:  # a task filed under a paused-out or finished project can still be picked by it
        if c["project_id"] not in listed and c["project"]:
            listed.add(c["project_id"])
            projects.append({"id": c["project_id"], "name": c["project"]})
    project = project if project == NO_PROJECT or project in {p["id"] for p in projects} else ""
    shown = [c for c in every if (show_tests or not c["test"]) and project in ("", c["project_id"])]
    teams = [
        (r["id"], reveal(r["name"]), r["color"])
        for r in await db.fetchall(
            "SELECT id, name, color FROM teams WHERE status != 'archived' ORDER BY name, id"
        )
    ]
    open_shown = [c for c in shown if c["stage"] in OPEN_STAGES]
    # besides the teams: one chip per agent that holds open tasks without a team, always one for Ayman, and "No team" for nobody's
    held = {
        c["team"]: (c["team_name"], c["color"])
        for c in open_shown
        if c["team"].startswith(AGENT_GROUP)
    }
    mine = AGENT_GROUP + OWNER_ID
    held.pop(mine, None)
    teams += [(k, name, color) for k, (name, color) in sorted(held.items())]
    teams.append((mine, "Ayman", AVATARS[sum(map(ord, OWNER_ID)) % len(AVATARS)]))
    if team == NO_TEAM or any(c["team"] == NO_TEAM for c in open_shown):
        teams.append((NO_TEAM, "No team", "slate"))
    if team.startswith(AGENT_GROUP) and team not in {t[0] for t in teams}:
        if done_of := next((c for c in shown if c["team"] == team), None):
            teams.append((team, done_of["team_name"], done_of["color"]))
    team = team if team in {t[0] for t in teams} else ""
    team_chips = [
        {"id": tid, "name": name, "color": color, "n": sum(1 for c in open_shown if c["team"] == tid)}
        for tid, name, color in teams
    ]  # fmt: skip
    n_all = sum(1 for c in shown if c["stage"] in OPEN_STAGES)
    hidden = sum(
        1
        for c in every
        if c["test"]
        and not show_tests
        and team in ("", c["team"])
        and project in ("", c["project_id"])
    )
    cards = [c for c in shown if team in ("", c["team"])]
    cards.sort(key=lambda c: c["updated_at"], reverse=True)
    counts = {st: sum(1 for c in cards if c["stage"] == st) for st in LABEL}
    stage = stage if stage in LABEL else ""
    open_rows = [c for c in cards if c["stage"] in OPEN_STAGES and stage in ("", c["stage"])]
    done = [c for c in cards if c["stage"] == "complete"]
    cutoff = _stamp(datetime.now(UTC) - timedelta(seconds=STALE_S))
    today = _stamp(  # since midnight in the console's zone, as stored (UTC)
        datetime.now(ZoneInfo(timefmt.zone_name())).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    )
    on_board = open_rows if stage != "complete" else []
    on_board = on_board + (done[:DONE_SHOWN] if stage in ("", "complete") else [])
    return {
        "view": view if view in VIEWS else VIEWS[0],
        "stage": stage,
        "team": team,
        "team_name": next(
            (t["name"] for t in team_chips if t["id"] == team), "all teams and agents"
        ),
        "project": project,
        "projects": projects,
        "teams": team_chips,
        "n_all": n_all,
        "fold": fold,
        "show_tests": show_tests,
        "older": older,
        "done_days": cardtruth.DONE_DAYS,
        "hidden_tests": hidden,
        "counts": counts,
        "n_open": sum(counts[s] for s in OPEN_STAGES),
        "open": open_rows,
        "done": done[:DONE_SHOWN],
        "done_today": sum(1 for c in done if c["updated_at"] >= today),
        "done_more": max(0, len(done) - DONE_SHOWN),
        "columns": [column(on_board, st, cutoff, fold) for st in LABEL if stage in ("", st)],
        "column_shown": COLUMN_SHOWN,
        "labels": LABEL,
        "chips": [(st, LABEL[st], counts[st]) for st in (*OPEN_STAGES, "complete")],
    }


async def can_take(db: Database, room_id: str) -> list[str]:
    """Whom a waiting task can be given to: the idle agents of its room (nobody else could claim it)."""
    members = {
        r["agent_id"]
        for r in await db.fetchall("SELECT agent_id FROM members WHERE room_id=?", (room_id,))
    }
    return [
        a["id"]
        for a in await agents.list_agents(db)
        if a["id"] in members
        and a["id"] != "ayman"
        and a["presence"]["status"] == "idle"
        and not services.is_service(a["id"])
    ]


async def loose_task(db: Database, task_id: str) -> dict[str, Any] | None:
    """One task of the pipeline for the drawer. The spec is peer text: shown autoescaped, truncated."""
    r = await db.fetchone(_SELECT + f" WHERE {_LIVE} AND t.message_id = ?", (task_id,))
    if r is None:
        return None
    row = _row(r)
    if row["team_id"]:
        above = await derive.parents(db) if derive.ON else set()
        row["moves"] = ",".join(moves(row, parent=row["id"] in above))
    return {
        **row,
        "spec": trunc(reveal(str(r["body"])), 4000),
        "created_at": r["created_at"],
        "updated_at": r["updated_at"],
        "result_ref": reveal(r["result_ref"] or ""),
        "waits": r["state"] == "submitted",
        "can_take": await can_take(db, r["room_id"]) if r["state"] == "submitted" else [],
        "asked": await db.fetchone(
            "SELECT at, json_extract(detail,'$.agent') AS agent FROM audit_log"
            " WHERE action='dashboard.assign' AND target=? ORDER BY at DESC, id DESC LIMIT 1",
            (task_id,),
        ),
        "ledger": await ledger.shown(db, task_id),  # TASK-243
    }
