"""WIDGET-ACCESS: what a connector Ayman trusts may read for the widgets on his phone: what needs him, and what is left of the two
Claude plans. Read only, plain values, nothing an app could take for an instruction. "Needs you" is Home's own list, cut by the
same rule as the morning message (hub/console/answerable), so the numbers agree. A failure raises: never an empty list."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.console import answerable, home, needs_card
from hub.console.agents_router import TAILNET_MCP
from hub.console.waiting import waiting
from hub.dashboard.router import _task_title
from hub.db.conn import Database
from hub.delivery import plan
from hub.delivery.morning import RESTING, plain, readable, short
from hub.messages import system_posts
from hub.projects import service as projects

BASE = TAILNET_MCP.removesuffix("/mcp")  # reachable on the tailnet only


def console_base(settings: Any) -> str:
    """Where a widget's link opens: the public address when the console is served there (behind the PIN), so that it opens
    without the tailnet; else the tailnet address."""
    if (
        settings
        and settings.public_enabled
        and settings.os_public_enabled
        and settings.public_base_url
    ):
        return settings.public_base_url.rstrip("/")
    return BASE


ITEMS, TITLE, TEXT = 20, 30, 300
OLD = timedelta(hours=24)  # waiting this long is for today
SECOND_NEEDS = "no reading from the second Claude account yet: a session on it has to report its status-line numbers to the hub"


def _stamp(at: datetime) -> str:
    """ISO 8601 with this machine's offset: what a widget reads."""
    return at.astimezone().isoformat(timespec="seconds")


def _local(at: str | None) -> str | None:
    """The same, for the hub's stored UTC stamp."""
    return _stamp(plan._t(at)) if at else None  # noqa: SLF001


_MAIL = re.compile(r"[^@\s<>()'\"]+@[^@\s<>()'\"]+\.\w+")


async def _hider(db: Database, state: Any) -> Callable[[str], str]:
    """Takes account names and e-mail addresses out of a text before it leaves: hub messages name the Claude account (a
    sign-in notice does), and a widget is told neither."""
    names = {r["account"] for r in await db.fetchall("SELECT DISTINCT account FROM agent_usage")}
    for entry in state.settings.plan_accounts:  # "label=shown name": a sign-in notice uses these
        names |= {part.strip() for part in entry.partition("=")[::2]}
    for r in await db.fetchall("SELECT metrics FROM machines WHERE metrics IS NOT NULL"):
        with contextlib.suppress(ValueError, AttributeError):
            for a in json.loads(r["metrics"]).get("accounts") or []:
                names |= {a.get("account"), a.get("name")}
    known = sorted((n for n in names if isinstance(n, str) and len(n) > 2 and n != plan.DEFAULT_ACCOUNT), key=len, reverse=True)  # fmt: skip
    rx = re.compile(r"(?<![\w-])(" + "|".join(map(re.escape, known)) + r")(?![\w-])", re.I) if known else None  # fmt: skip

    def hide(text: str) -> str:
        text = _MAIL.sub("a Claude account", text or "")
        return rx.sub("a Claude account", text) if rx else text

    return hide


def _cut(text: str, n: int = TEXT) -> str:
    """Whole words only."""
    words = " ".join((text or "").split())
    return words if len(words) <= n else words[: words.rfind(" ", 0, n)].rstrip(" ,;:-") + "…"


async def _due(db: Database, row: dict[str, Any]) -> str | None:
    if ask := row.get("ask"):
        r = await db.fetchone("SELECT deadline FROM owner_asks WHERE id=?", (ask.get("id"),))
        return r["deadline"] if r else None
    if row.get("task_id"):
        r = await db.fetchone("SELECT due_at FROM tasks WHERE message_id=?", (row["task_id"],))
        return r["due_at"] if r else None
    return None


async def _item(
    db: Database, row: dict[str, Any], now: datetime, hide: Callable[[str], str], base: str
) -> tuple[tuple, dict[str, Any]]:
    ask = row.get("ask") or {}
    title = plain(hide(row["title"]))
    stops = bool(row.get("blocked") or ask.get("card"))
    question = ask.get("question") or (
        row["why"] if row["type"] == "task" and row.get("blocked") else title
    )
    if row["type"] == "agent":
        question = answerable.question_of(question)
    due, since = await _due(db, row), row.get("since")
    if stops:
        urgency = "now"
    elif (due and plan._t(due) - now <= OLD) or (since and now - plan._t(since) >= OLD):  # noqa: SLF001
        urgency = "today"
    else:
        urgency = "can_wait"
    href = row.get("href") or "/dashboard"
    item = {
        "id": row["key"],
        "title": short(title, TITLE),
        "question": _cut(plain(hide(question))),
        "suggested_answer": _cut(hide(ask["default"])) if ask.get("default") else None,
        "project": hide(row["team"]["name"]) if row.get("team") else None,
        "blocks": _cut(hide(ask["card"]) if ask.get("card") else title, 80) if stops else None,
        "urgency": urgency,
        "waiting_since": _local(since),
        "deadline": _local(due),
        "link": base + href if href.startswith("/") else None,
    }
    # work stopped because of him first, then the nearest deadline, then the longest wait
    return (not stops, due or "9999", since or "9999"), item


def _other(r: dict[str, Any], hide: Any, base: str) -> tuple[tuple[bool, str, str], dict[str, Any]]:
    """What is not a row of the card: a sign-in, a thing nobody owns, a tap or a question of the Board, a pad item."""
    title, since = plain(hide(str(r["title"]))), r.get("since") or None
    key = str(r.get("key") or "")
    item = {
        # a sign-in's own key holds the account's label: only a digest of a key leaves
        "id": hashlib.sha256(key.encode()).hexdigest()[:16] if key else f"pad:{r['id']}",
        "title": short(title, TITLE),
        "question": _cut(title),
        "suggested_answer": None,
        "project": hide(r["project_name"]) if r.get("project_name") else None,
        "blocks": None,
        "urgency": "now" if r.get("kind") == "Sign in" else "can_wait",
        "waiting_since": _local(since),
        "deadline": None,
        "link": base + "/dashboard",
    }
    return (True, "9999", since or "9999"), item


async def needs(db: Database, state: Any, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    found = await waiting(db, state, system_posts.OWNER, now)  # the hub's one list
    hide = await _hider(db, state)
    base = console_base(getattr(state, "settings", None))
    ranked = sorted(
        [
            await _item(db, r["row"] | {"title": r["title"]}, now, hide, base)
            if r.get("row")
            else _other(r, hide, base)
            for r in found.rows
        ],
        key=lambda x: x[0],
    )
    return {
        "generated_at": _stamp(now),
        "count": len(ranked),
        "items": [item for _, item in ranked[:ITEMS]],
    }


async def _plan(db: Database, account: str, label: str, now: datetime) -> dict[str, Any]:
    async with db.read() as c:
        rows = await plan._readings(c, account)  # noqa: SLF001  # under any of its names
    newest = max(r["captured_at"] for r in rows)
    # use only rises inside a window, so an older figure of a window still open is worth showing, marked as not current
    five, five_at = plan.window(rows, "five_hour_pct", "five_hour_resets_at", now)
    week, week_at = plan.window(rows, "seven_day_pct", "seven_day_resets_at", now)
    return {
        "label": label,
        "measured": True,
        "five_hour_used_pct": five,
        "five_hour_resets_at": _local(five_at),
        "weekly_used_pct": week,
        "weekly_resets_at": _local(week_at),
        "measured_at": _local(newest),
        "current": (now - plan._t(newest)).total_seconds() <= plan.STALE_S,  # noqa: SLF001
    }


async def plans(db: Database, now: datetime | None = None) -> dict[str, Any]:
    """The main plan and the other one last heard from. The account's own name is not given out."""
    now = now or datetime.now(UTC)
    heard = await db.fetchall(
        "SELECT account, MAX(captured_at) AS at FROM agent_usage GROUP BY account ORDER BY at DESC"
    )
    names = [plan.canonical(r["account"]) for r in heard]  # an alias of an account is that account
    other = next((a for a in names if a != plan.DEFAULT_ACCOUNT), None)
    main = plan.DEFAULT_ACCOUNT in names
    out = [
        await _plan(db, plan.DEFAULT_ACCOUNT, "Main plan", now)
        if main
        else {"label": "Main plan", "measured": False, "needs": "no reading from it yet"},
        await _plan(db, other, "Second plan", now)
        if other
        else {"label": "Second plan", "measured": False, "needs": SECOND_NEEDS},
    ]
    return {"generated_at": _stamp(now), "plans": out}


async def pad_notes(pad: Any, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    open_ = [n for n in await pad.notes(now) if n.state in ("waiting", "held", "ask", "kept")]
    hide = await _hider(pad.db, pad.state)
    return {
        "generated_at": _stamp(now),
        "notes": [
            {
                "id": n.id,
                "text": _cut(hide(n.text), 500),
                "created_at": _stamp(n.created_at),
                "from": hide(n.source) if n.source else "Ayman",
            }
            for n in sorted(open_, key=lambda n: (n.created_at, n.id), reverse=True)[:30]
        ],
    }


# ---- projects and what to start ----------------------------------------------------------------------------------------
PROJECTS, STARTS = 40, 3


async def _open_projects(db: Database) -> list[Any]:
    """The Work page's own projects that are open or paused, without what is only an unclear guess with nobody on it."""
    return [p for p in await projects.list_projects(db) if not (p.unclear and not p.owners)]


async def _by_project(db: Database, ids: list[str]) -> dict[str, dict[str, Any]]:
    rows = await db.fetchall(
        "SELECT goal_id, SUM(state='working') AS doing, SUM(state='review') AS review,"
        " MAX(CASE WHEN state IN ('working','review','completed') THEN updated_at END) AS moved"
        " FROM tasks WHERE goal_id IN (SELECT value FROM json_each(?)) GROUP BY goal_id",
        (json.dumps(ids),),
    )
    return {r["goal_id"]: dict(r) for r in rows}


async def _asked_of_him(db: Database, state: Any, now: datetime) -> set[str]:
    """Projects with something on his Needs-you list, by the card it is about."""
    card = await needs_card.build(db, state, system_posts.OWNER, now)
    found = await answerable.split(db, system_posts.OWNER, card["rows"])
    cards = [row["task_id"] for row in found.answer if row.get("task_id")]
    rows = await db.fetchall(
        "SELECT DISTINCT goal_id FROM tasks WHERE goal_id IS NOT NULL AND message_id IN (SELECT value FROM json_each(?))",
        (json.dumps(cards),),
    )
    return {r["goal_id"] for r in rows}


async def progress(db: Database, state: Any, now: datetime | None = None) -> dict[str, Any]:
    """One entry per project of the Work page, counted from its cards (canceled ones are in neither number). `waiting_on` says
    only what is recorded: owner, review or nothing; that a project waits on a test run is written down nowhere."""
    now = now or datetime.now(UTC)
    open_ = await _open_projects(db)
    counts = await _by_project(db, [p.id for p in open_])
    his = await _asked_of_him(db, state, now)
    hide = await _hider(db, state)
    out = []
    for p in open_:
        got = counts.get(p.id, {})
        doing, review = got.get("doing") or 0, got.get("review") or 0
        waiting = "owner" if p.id in his or not p.owners else "review" if review and not doing else "nothing"  # fmt: skip
        out.append(
            {
                "id": p.id,
                "name": _cut(hide(p.name), 80),
                "tasks_done": p.tasks_done,
                "tasks_total": p.tasks_total,
                "tasks_in_progress": doing,
                "waiting_on": waiting,
                "due": _local(p.due_at) if p.due_at and "T" in p.due_at else p.due_at,
                "last_progress_at": _local(got.get("moved")),
                "moved": got.get("moved") or "",
            }
        )
    out.sort(key=lambda x: x["moved"], reverse=True)
    out.sort(
        key=lambda x: x["waiting_on"] != "owner"
    )  # stable: his first, then the latest progress
    for x in out:
        del x["moved"]
    return {
        "generated_at": _stamp(now),
        "count": len(out),
        "projects": out[:PROJECTS],
    }


async def start_next(db: Database, state: Any, now: datetime | None = None) -> dict[str, Any]:
    """Cards of open projects that nobody has started and nothing blocks, for teams with no card in work. It starts nothing."""
    now = now or datetime.now(UTC)
    open_ = {p.id: p for p in await _open_projects(db) if p.state == "open"}
    busy = {
        r["team_id"]
        for r in await db.fetchall("SELECT DISTINCT team_id FROM tasks WHERE state='working'")
    }
    rows = await db.fetchall(
        "SELECT t.message_id, t.title, t.goal_id, t.team_id, t.due_at, m.body, m.data, m.created_at, tm.name AS team"
        " FROM tasks t JOIN messages m ON m.id=t.message_id JOIN teams tm ON tm.id=t.team_id AND tm.status='running'"
        " WHERE t.state='submitted' AND t.goal_id IN (SELECT value FROM json_each(?)) AND NOT EXISTS"
        " (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)",
        (json.dumps(list(open_)),),
    )
    free = [r for r in rows if r["team_id"] not in busy]
    free.sort(
        key=lambda r: (r["due_at"] or open_[r["goal_id"]].due_at or "9999", r["created_at"], r["message_id"])
    )  # fmt: skip
    hide = await _hider(db, state)
    out, taken = [], set()
    for r in free:
        if r["team_id"] in taken:  # one per team: it is what that team could start
            continue
        taken.add(r["team_id"])
        p = open_[r["goal_id"]]
        due = r["due_at"] or p.due_at
        day = (_local(due) if "T" in due else due) if due else _local(r["created_at"])
        when = datetime.fromisoformat(day).date().isoformat() if day else ""  # his day, not UTC's
        why = f"{'due' if due else 'waiting since'} {when}"
        out.append(
            {
                "id": r["message_id"],
                "title": _cut(plain(hide(r["title"] or _task_title(r["body"], r["data"]))), 80),
                "project": _cut(hide(p.name), 80),
                "why_now": f"{why}; {hide(r['team'])} has nothing in work",
                "free_team": hide(r["team"]),
            }
        )
        if len(out) == STARTS:
            break
    return {"generated_at": _stamp(now), "tasks": out}


# ---- what goes on, and what got done --------------------------------------------------------------------------------------
LINES, LINE = 4, 40
_CARDS = (
    "SELECT t.title, t.assignee_id, t.claimed_at, t.updated_at, m.data, tm.name AS team, g.title AS project FROM tasks t"
    " JOIN messages m ON m.id=t.message_id LEFT JOIN teams tm ON tm.id=t.team_id LEFT JOIN goals g ON g.id=t.goal_id "
)


# a message or card id, a task number, a commit: nothing a person reads
_ID = re.compile(
    r"(?i:\b[0-9a-hjkmnp-tv-z]{26}\b)|\b(?:[A-Z]{2,}|[Tt]ask)-\d+\b|\b(?=[a-f]*\d)(?=\d*[a-f])[0-9a-f]{7,40}\b"
)


async def _agent_ids(db: Database) -> set[str]:
    """Every agent's id and other names, in small letters. One that is a plain word ("lead") is a word in a title, not an id."""
    rows = await db.fetchall("SELECT id FROM agents UNION SELECT alias FROM agent_aliases")
    return {r["id"].lower() for r in rows if not r["id"].isalpha()}


def _line(title: str, project: str | None, agent_ids: set[str]) -> str:
    """The task in words for a person, cut after a word; its project when its own title is not that or names an id; "" when neither
    will do."""
    for text in (title, project or ""):
        if _ID.search(text) or agent_ids & set(re.findall(r"[\w-]+", text.lower())):
            continue
        if words := readable(text, 500):
            return words if len(words) <= LINE else short(words, LINE - 1)
    return ""


def _lines(rows: list[Any], at: str, key: str, hide: Callable[[str], str], ids: set[str]) -> list[dict[str, Any]]:  # fmt: skip
    out: list[dict[str, Any]] = []
    said: set[str] = set()
    for r in rows:
        # no title: never the message's own first line
        line = _line(hide(r["title"] or _task_title("", r["data"])), hide(r["project"] or ""), ids)
        if not line or line in said:
            continue
        said.add(line)
        out.append({"line": line, "team": hide(r["team"]) if r["team"] else None, key: _local(r[at] or r["updated_at"])})  # fmt: skip
        if len(out) == LINES:
            break
    return out


async def now_done(db: Database, state: Any, now: datetime | None = None) -> dict[str, Any]:
    """Counted as the morning message counts: without teams that rest, blocked cards (now) and test agents. Only a card's title
    or its project's name is shown, never a message or what an agent was asked."""
    now = now or datetime.now(UTC)
    doing = await db.fetchall(
        _CARDS + f"WHERE t.state='working' AND tm.status NOT IN {RESTING} AND NOT EXISTS"
        " (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
        " ORDER BY COALESCE(t.claimed_at, t.updated_at) DESC, t.message_id DESC"
    )
    since = (now - timedelta(hours=24)).astimezone(UTC).isoformat(timespec="milliseconds")
    done = await db.fetchall(
        _CARDS + "WHERE t.state='completed' AND t.updated_at >= ? ORDER BY t.updated_at DESC, t.message_id DESC",
        (since.replace("+00:00", "Z"),),
    )  # fmt: skip
    doing, done = ([r for r in rows if not home.is_test(r["assignee_id"] or "")] for rows in (doing, done))  # fmt: skip
    hide = await _hider(db, state)
    ids = await _agent_ids(db)
    return {
        "generated_at": _stamp(now),
        "working_count": len(doing),
        "now": _lines(doing, "claimed_at", "since", hide, ids),
        "done_24h": len(done),
        "done": _lines(done, "updated_at", "at", hide, ids),
    }
