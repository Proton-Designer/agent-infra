"""Home's "Needs you" card (NEEDS-YOU, option A): one row per thing that waits for Ayman, grouped by team, answered in place.

Rows come from two places: pipeline tasks of any team that wait on him (blocked on the owner, or waiting for input; in review when he
posted them), and what the Needs-you aggregator already shows (messages from agents, owner questions, a directive). Hub chores and
#ops notices are only counted: they are one line under the card. Everything an agent wrote is data here: plain text, capped,
autoescaped by the template. Acting on a row goes through the same task functions as everywhere else, as the owner the session says."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from hub.auth.deps import AuthContext
from hub.console import blocker_pass, home
from hub.console import service as svc
from hub.console.text import reveal
from hub.db.conn import Database
from hub.rooms.errors import HubError
from hub.teams import ask_owner, cardtruth

TAGS = {"review": "Review", "answer": "Answer", "do": "Do"}
MESSAGE_MAX = 900
NOTE_MAX = 2000
ASKS_MAX = 8
SYSTEM_KINDS = ("ops", "paused", "oauth", "ring", "dod")
_NUMBERED = re.compile(r"^\s*\d{1,2}[.)]\s+(\S.*)$")

CHANGED = "this changed since you saw it; read it again"
# a task waits for him: blocked on him, a task HE posted that asks for input, or a card he posted that is up for review. Agents
# waiting for each other never do (an answer from here is posted as his own words)
_TASKS = (
    "SELECT t.message_id AS id, t.state, t.team_id, t.goal_id, t.assignee_id, t.updated_at, t.title, m.sender_id, m.body, m.data,"
    " b.id AS blocker_id, b.reason, b.created_at AS blocked_at, b.created_by, b.on_kind, b.on_id, g.title AS goal_title, g.team_id AS goal_team"
    " FROM tasks t JOIN messages m ON m.id=t.message_id"
    " LEFT JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
    " LEFT JOIN goals g ON g.id=t.goal_id"
    " WHERE t.state IN ('input_required','review') AND ((b.on_kind='owner' AND b.on_id=:owner) OR (b.on_kind IS NULL AND m.sender_id=:owner))"
    # one that waits for his answer to an open question is not listed twice: the question has its own row, naming the card
    f" AND NOT {ask_owner.PENDING_SQL}"
)
# everything of a task row that, if it changed, makes what he read and what he would act on two different things
_SEEN = (
    "id", "state", "team_id", "goal_id", "assignee_id", "updated_at", "title", "sender_id", "body", "data", "blocker_id", "reason",
    "blocked_at", "created_by", "on_kind", "on_id",
)  # fmt: skip


def _digest(r: Any) -> str:
    return hashlib.sha256(json.dumps([r[k] for k in _SEEN]).encode()).hexdigest()


def _shown(c: dict[str, Any]) -> str:
    """The digest of what the page shows of one of the aggregator's cards; its Done and Snooze are bound to it. "Has not read ...
    for N min" counts up by itself, so only whom it is about counts there."""
    parts = [(p["type"], p["ref"], "" if p["type"] == "unread" else p["text"]) for p in c["parts"]]
    said = [
        c["key"],
        c["count"],
        c["latest_at"],
        parts,
        c.get("ask"),
        "" if c["kind"] == "agent" else c.get("summary"),
        c.get("body"),  # a notice is shown in full, past what its summary holds
    ]
    return hashlib.sha256(json.dumps(said).encode()).hexdigest()


def stamp(key: str, seen: str) -> str:
    """What the form carries: the row's digest signed with the owner's console session, so only a page he was shown can make it."""
    return hmac.new(key.encode(), seen.encode(), hashlib.sha256).hexdigest()


def matches(key: str, seen: str, given: str) -> bool:
    return bool(key) and hmac.compare_digest(stamp(key, seen).encode(), given.encode())


def _unchanged(owner: str, task_id: str, key: str, given: str) -> Callable[[Any], Awaitable[None]]:
    """For the write that acts: run first, inside its transaction, so nothing can be swapped between the check and the change."""

    async def check(c: Any) -> None:
        async with c.execute(
            _TASKS + " AND t.message_id=:only", {"owner": owner, "only": task_id}
        ) as cur:
            r = await cur.fetchone()
        if r is None or not matches(key, _digest(r), given):
            raise HubError(409, CHANGED)

    return check


def _block(text: str | None, limit: int = MESSAGE_MAX) -> str:
    """Peer text kept in lines, hidden characters shown, capped."""
    lines = [reveal(x).rstrip() for x in (text or "").splitlines()]
    out = "\n".join(lines).strip()
    return out if len(out) <= limit else out[: limit - 1] + "…"


def _spec(body: str, data: str | None) -> str:
    try:
        d = json.loads(data) if data else None
        spec = d.get("task", {}).get("spec") if isinstance(d, dict) else None
    except (ValueError, AttributeError):
        spec = None
    if isinstance(spec, str) and spec.strip():
        return spec
    return "\n".join(body.splitlines()[1:])


def numbered_asks(*texts: str | None) -> list[str]:
    """The numbered lines of the first text that has at least two ("1. Xcode installed?"): one input is offered for each."""
    for text in texts:
        found = [m.group(1) for x in (text or "").splitlines() if (m := _NUMBERED.match(reveal(x)))]
        if len(found) >= 2:
            return [home._text(x, 100) for x in found[:ASKS_MAX]]
    return []


def kind_of(state: str, blocked: bool, reason: str, asks: list[str]) -> str:
    if state == "review" and not blocked:
        return "review"
    if not blocked or asks or "?" in reason:
        return "answer"
    return "do"


async def _teams(db: Database) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in await db.fetchall("SELECT id, name, color, status FROM teams"):
        goal = await db.fetchone(
            "SELECT title FROM goals WHERE team_id=? AND archived_at IS NULL AND status='active' ORDER BY updated_at DESC LIMIT 1",
            (r["id"],),
        )
        out[r["id"]] = {
            "id": r["id"],
            "name": home._text(r["name"], 80),
            "color": r["color"] if re.fullmatch(r"[a-z]{1,16}", r["color"] or "") else "blue",
            "status": r["status"],
            "goal": home._text(goal["title"], 90) if goal else "",
        }
    return out


async def task_rows(
    db: Database, owner: str, now: datetime, only: str | None = None
) -> list[dict[str, Any]]:
    """The pipeline tasks that wait for the owner, oldest first (`only` = one task id, to act on it)."""
    from hub.dashboard.router import _task_title

    info, teams = await home._agent_info(db), await _teams(db)
    sql = _TASKS + f" AND (t.team_id IS NULL OR {cardtruth.HELD_SQL.replace('?', ':held')})"
    params = {"owner": owner, "held": cardtruth.held_cut(now)}
    if only:
        sql += " AND t.message_id=:only"
        params["only"] = only
    out = []
    passed = await blocker_pass.shown(db)
    for r in await db.fetchall(sql + " ORDER BY t.updated_at LIMIT 100", params):
        p = passed.get(r["blocker_id"] or "")
        if p and p["state"] == "trying":  # an agent has it first
            continue
        who = r["assignee_id"] or r["created_by"] or r["sender_id"]
        i = info.get(who, {})
        team = teams.get(r["team_id"] or "")
        if who != owner and home.is_test(who, i.get("revoked", False)):
            continue
        title = home._text(r["title"] or _task_title(r["body"], r["data"]), 120)
        reason = r["reason"] or ""
        spec = _spec(r["body"], r["data"])
        asks = home._asks(r["data"]) or numbered_asks(reason, spec)
        kind = kind_of(r["state"], r["on_kind"] is not None, reason, asks)
        since = r["blocked_at"] or r["updated_at"]
        if kind == "review":
            why = "Waiting for your review"
        else:
            why = home._text(reason, 140) if reason else "Waiting for your answer"
        goal = home._text(r["goal_title"], 90) if r["goal_title"] else ""
        out.append(
            {
                "key": f"task:{r['id']}", "seen": _digest(r), "marks": [(f"task:{_digest(r)}", "")], "type": "task", "task_id": r["id"], "kind": kind, "tag": TAGS[kind], "title": title,
                "why": why, "since": since, "age": svc.ago(since, now) if since else "now", "team": team,
                "goal": f"{'Project' if r['goal_team'] else 'Goal'} · {goal}" if goal else "", "goal_title": goal,
                "from_name": home.friendly_name(who, i), "message": _block("\n\n".join(x for x in (reason, spec) if x)),
                "asks": asks, "blocked": r["on_kind"] is not None, "state": r["state"], "passed": p,
                "href": f"/dashboard/work/teams/{team['id']}#task-{r['id']}" if team else "/dashboard/work", "link": "Open card",
            }
        )  # fmt: skip
    return out


def _item_row(c: dict[str, Any], teams: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """One of the aggregator's cards as a row; None when its tasks are all it had (they have rows of their own)."""
    base = {
        "key": c["key"], "type": c["kind"], "task_id": None, "since": c["since"], "age": c["age"], "goal": "", "goal_title": "",
        "asks": [], "team": teams.get((c.get("team") or {}).get("id", "")), "link": "Open",
        "seen": _shown(c), "latest_at": c["latest_at"], "dm_top": c.get("dm_top", 0), "marks": c.get("marks", []),
        "left_out": c.get("left_out", []),
    }  # fmt: skip
    if c["kind"] == "ask":
        a = c["ask"]
        return base | {
            "kind": "answer", "tag": TAGS["answer"], "title": a["question"],
            "why": c["title"] + (f" · card “{a['card']}”" if a.get("card") else ""), "from_name": c["title"],
            "message": a["question"], "ask": a, "href": "",
        }  # fmt: skip
    if c["kind"] == "directive":
        return base | {
            "kind": "do", "tag": TAGS["do"], "title": c["short"], "why": "A project waits for you", "from_name": "",
            "message": c["summary"], "href": c["href"],
        }  # fmt: skip
    parts = [p for p in c["parts"] if p["type"] not in ("task", "blocker")]
    if not parts:
        return None
    said = parts[-1]["text"]
    n = c["count"] - (len(c["parts"]) - len(parts))
    return base | {
        "kind": "answer", "tag": TAGS["answer"], "title": home._text(said, 120),
        "why": f"{c['name']}" + (f" · {n} items" if n > 1 else ""), "from_name": c["name"], "sent_at": parts[-1]["at"],
        "message": "\n".join(p["text"] for p in parts[-5:]), "href": c["href"], "link": "Open chat",
    }  # fmt: skip


async def build(
    db: Database,
    app_state: Any,
    owner: str,
    now: datetime,
    gathered: tuple[list[dict[str, Any]], int] | None = None,
    *,
    on_home: bool = False,
) -> dict[str, Any]:
    """`gathered` = the aggregator's (items, snoozed) the caller already shows: the card and its stamps must be of those very
    items, never of a second look."""
    items, snoozed = gathered or (await home._needs_items(db, app_state, owner, now, on_home=on_home))[:2]  # fmt: skip
    teams = await _teams(db)
    hidden_until = await home._ack_times(db, owner, home.SNOOZE)
    gone = await home._ack_times(db, owner, home.DISMISS)
    stamp = home._iso(now)
    rows = []
    for row in await task_rows(db, owner, now):
        if hidden_until.get(row["key"], "") > stamp:
            snoozed += 1
        elif not home.dismissed(gone, row["key"], row["marks"]):
            rows.append(row)
    system: list[
        dict[str, Any]
    ] = []  # hub-level cards, each with its own Dismiss under the system line
    notices = []  # each #ops notice: read and cleared one by one under the system line
    for c in items:
        if c["kind"] == "ops":
            notices.append(
                {"key": c["key"], "preview": c["summary"], "text": c["body"], "age": c["age"], "seen": _shown(c), "latest_at": c["latest_at"], "marks": c["marks"]}
            )  # fmt: skip
        elif c["kind"] in SYSTEM_KINDS:
            system.append(
                {"key": c["key"], "text": c["summary"], "seen": _shown(c), "marks": c["marks"]}
            )
        elif row := _item_row(c, teams):
            rows.append(row)
    rows.sort(key=lambda r: r["since"] or "9999")  # oldest first; undated last
    groups: dict[str, dict[str, Any]] = {}
    for r in rows:
        t = r["team"]
        g = groups.setdefault(
            t["id"] if t else "", {"team": t, "name": t["name"] if t else "Other", "rows": [], "goal": ""}
        )  # fmt: skip
        g["rows"].append(r)
        g["goal"] = g["goal"] or r["goal_title"] or (t["goal"] if t else "")
    ordered = sorted(groups.values(), key=lambda g: g["team"] is None)  # "Other" last
    return {
        "count": len(rows),
        "rows": rows,
        "groups": ordered,
        "system": len(system),
        "system_items": system,
        "notices": notices,
        # every aggregator card, also those with no row of their own here (the JSON API names them): what Done/Snooze bind to
        "bound": [
            {
                "key": c["key"],
                "seen": _shown(c),
                "latest_at": c["latest_at"],
                "dm_top": c.get("dm_top", 0),
                "marks": c.get("marks", []),
            }
            for c in items
        ],
        "snoozed": snoozed,
    }


async def shown_items(
    db: Database,
    app_state: Any,
    owner: str,
    key: str,
    pairs: list[tuple[str, str]],
    now: datetime,
) -> list[dict[str, Any]]:
    """Of (item, stamp) pairs, the items that are still as that stamp was made for (`key` = the session's secret), as they are now."""
    card = await build(db, app_state, owner, now, on_home=True)
    rows = [*card["rows"], *card["bound"]]
    if any(item.startswith("health:") for item, _ in pairs):
        bar = await svc.status_bar(db, app_state, owner)
        rows += await home.health_items(db, owner, bar["system"]["problems"], now)
    return [
        r
        for item, given in pairs
        if (
            r := next(
                (r for r in rows if r["key"] == item and matches(key, r["seen"], given)), None
            )
        )
    ]


async def shown_item(
    db: Database, app_state: Any, owner: str, item: str, key: str, given: str, now: datetime
) -> dict[str, Any]:
    """The item `item` as it is now, if `given` is the stamp of exactly that; else 409."""
    found = await shown_items(db, app_state, owner, key, [(item, given)], now)
    if not found:
        raise HubError(409, CHANGED)
    return found[0]


def _note(action: str, form: dict[str, str], row: dict[str, Any]) -> str:
    free = form.get("note", "").strip()
    if action == "done":
        return "done by Ayman" + (f": {free}" if free else "")
    answers = [
        f"{n}. {ask} {form.get(f'a{n}', '').strip()}"
        for n, ask in enumerate(row["asks"], 1)
        if form.get(f"a{n}", "").strip()
    ]
    return "\n".join([*answers, *([free] if free else [])])


async def act(
    db: Database, app_state: Any, ctx: AuthContext, task_id: str, action: str, form: dict[str, str], now: datetime, key: str
) -> str:  # fmt: skip
    """One button on a task row. `ctx` is the owner session: nothing in the form says who is acting. `key` is that session's secret:
    `form["seen"]` must be the stamp of the row as it still is, else nothing happens. Returns the line to show."""
    from hub.delivery import tasks as dtasks
    from hub.limits import get_limits
    from hub.teams import pipeline

    if ctx.tier != "owner":
        raise HubError(403, "only the owner can answer")
    found = await task_rows(db, ctx.agent_id, now, only=task_id)
    given = form.get("seen", "")
    if not found or not matches(key, found[0]["seen"], given):
        raise HubError(409, CHANGED)
    row = found[0]
    check = _unchanged(ctx.agent_id, task_id, key, given)
    allowed = {"review": ("approve", "changes"), "answer": ("answer",), "do": ("done",)}[
        row["kind"]
    ]
    if row["passed"] and row["blocked"]:
        allowed = (*allowed, "not_needed")
    if action not in allowed:
        raise HubError(422, "that action does not fit this card")
    note = _note(action, form, row)
    if action == "not_needed":
        note = "Not needed: Ayman says to drop this wait" + (f". {note}" if note else "")
    if action == "answer" and not note:
        raise HubError(422, "write an answer first")
    if len(note) > NOTE_MAX:
        raise HubError(422, f"at most {NOTE_MAX} characters")
    to_state = {
        "approve": "completed",
        "changes": "working",
        "answer": "working",
        "done": "working",
        "not_needed": "working",
    }[action]
    if row["team"] is None:  # a plain task, outside any pipeline
        await dtasks.update_task(
            db, ctx, task_id, to_state, note or None, None, get_limits(app_state), app_state.notifier, check=check
        )  # fmt: skip
    elif action in ("approve", "changes"):
        stage = "complete" if action == "approve" else "in_progress"
        await pipeline.move_task(db, app_state, ctx, task_id, stage, note or None, check=check)
    else:
        await pipeline.owner_resume(db, app_state, ctx, task_id, note, check=check)
    where = f" ({row['team']['name']})" if row["team"] else ""
    return f"Sent to {row['from_name']}{where}"
