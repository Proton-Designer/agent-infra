"""What the new Home shows (docs/board/DESIGN-B.md, section 4): the body of the page and its two panels.

Needs you is the present card (hub/console/needs_card) row for row, with its stamps, plus one "Assign" row per open project that
has no owner. Projects and crews come from hub/projects, never from the agent that asks. Everything an agent or an outside source
wrote is plain text here: capped, hidden characters made visible, escaped by the template."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from hub.agents import personas_requests
from hub.auth.deps import AuthContext
from hub.console import blocker_pass, board_view, claude_view, home, needs_card, needs_sent, timefmt
from hub.console import board_owners_view as owners_view
from hub.console.text import clean, reveal
from hub.db.conn import Database
from hub.db.util import now
from hub.domains import service as domains
from hub.domains.mode import board_mode
from hub.domains.service import Owner
from hub.projects import asks
from hub.projects import service as projects
from hub.teams import directive_files

URL = "/dashboard/home-next"
TONES = {"Assign": "warn", "Decide": "bad", "Answer": "go", "Review": "go", "Do": "ok"}
KIND_WORDS = {"decide": "Decide", "answer": "Answer", "review": "Review", "do": "Do"}
TABS = (("tasks", "Tasks"), ("files", "Files"), ("messages", "Messages"), ("history", "History"))
GREETINGS = ((5, "Good evening"), (12, "Good morning"), (18, "Good afternoon"))


@dataclass
class Ctx:
    """One look at the hub, shared by the body and a panel."""

    db: Database
    state: Any
    ctx: AuthContext
    cookie: str
    now: datetime
    zone: ZoneInfo
    h: dict[str, Any]
    open: list[Any]
    rows: list[dict[str, Any]]
    choices: list[domains.Choice]
    tree: list[domains.Domain]
    agents: dict[str, dict[str, Any]]  # names, as the present card says them
    board: dict[str, Any] | None = None  # the Board's questions and items, once the menu is six


def slug(text: str) -> str:
    """Safe in an id and in a CSS selector."""
    return re.sub(r"[^A-Za-z0-9_-]", "-", text)


def safe_link(url: str) -> str:
    """Only https, or a page of this console. Anything else is not a link."""
    u = (url or "").strip()
    if len(u) > 500 or any(ord(c) < 33 or c in '\\"<>' for c in u):
        return ""
    if u.startswith("https://") and len(u) > 8:
        return u
    if u.startswith("/dashboard/") and ".." not in u:
        return u
    return ""


def people(names: Sequence[str]) -> str:
    if len(names) < 3:
        return " and ".join(names)
    return f"{names[0]} and {len(names) - 1} others"


def _local(value: str | None, zone: ZoneInfo) -> tuple[date, datetime | None] | None:
    """A stored day or instant as (day in the console's zone, the instant or None for a bare day)."""
    if not value:
        return None
    try:
        if len(value) == 10:
            return date.fromisoformat(value), None
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    at = (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(zone)
    return at.date(), at


def day_word(d: date, today: date) -> str:
    """'today', 'tomorrow', 'Friday', 'Jan 5'."""
    ahead = (d - today).days
    if ahead == 0:
        return "today"
    if ahead == 1:
        return "tomorrow"
    if 1 < ahead < 7:
        return f"{d:%A}"
    return f"{d:%b} {d.day}" + (f", {d.year}" if abs((d - today).days) > 300 else "")


def due(value: str | None, v: Ctx) -> dict[str, Any] | None:
    got = _local(value, v.zone)
    if not got:
        return None
    today = v.now.astimezone(v.zone).date()
    return {"word": day_word(got[0], today), "now": got[0] <= today}


def when(value: str | None, v: Ctx) -> str:
    got = _local(value, v.zone)
    if not got:
        return ""
    today = v.now.astimezone(v.zone).date()
    day, at = got
    clock = timefmt.clock(at) if at else ""
    if day == today:
        return clock or "today"
    word = "Yesterday" if day == today - timedelta(days=1) else day_word(day, today).capitalize()
    if day < today and (today - day).days > 1:
        word = f"{day:%b} {day.day}"
    return f"{word}, {clock}" if clock else word


def owner_names(owners: Sequence[Owner], v: Ctx) -> list[str]:
    return ["You" if o.kind == "me" else n for o, n in zip(owners, owners_view.names(owners, v.choices), strict=True)]  # fmt: skip


def domain_of(domain_id: str | None, v: Ctx) -> domains.Domain | None:
    return next((d for d in v.tree if d.id == domain_id), None)


def owner_menu(key: str, project: Any, v: Ctx, *, target: str, panel: str = "") -> dict[str, Any]:
    dom = domain_of(project.domain_id, v)
    up = clean(dom.name, 60) if dom else ""
    own = None if project.inherited and dom else project.owners
    fields = {"project": project.id} | ({"panel": panel} if panel else {})
    return owners_view.menu(
        key, clean(project.name, 80), own, dom.owners if dom else (), v.choices, f"{URL}/owners", fields,
        up=up, empty="Not decided", short=True, target=target,
    )  # fmt: skip


def loose(p: Any) -> bool:
    return bool(p.unclear and not p.owners)


async def light(db: Database, state: Any, card: dict[str, Any], now: datetime) -> Ctx:
    """The rows of Needs you alone, from a card already built: for a count, without the rest of a page (and without the status
    bar, which asks for this count itself)."""
    async with db.read() as c:
        choices = await domains.choices(c, now, outside=True)
        tree = await domains.tree(c)
    zone = ZoneInfo(timefmt.zone_of(state.settings))
    v = Ctx(db, state, None, "", now, zone, {"needs": {"card": card}}, [], [], choices, tree, await home._agent_info(db))  # type: ignore[arg-type]  # fmt: skip
    v.open = list(await projects.list_projects(db))
    if await board_mode(db, state.settings.board) == "on":
        v.board = await board_view.needs(state.board, now, timedelta(days=7))
    v.rows = await needs(v)
    return v


async def load(
    db: Database, state: Any, ctx: AuthContext, cookie: str, *, hidden: bool = False
) -> Ctx:
    now = datetime.now(UTC)
    h = await home.build(db, state, ctx, now=now, include_hidden=hidden)
    card = h["needs"]["card"]
    for r in [*card["rows"], *card["notices"], *card["system_items"]]:
        r["stamp"] = needs_card.stamp(cookie, r["seen"])  # his buttons send back what he was shown
    async with db.write() as c:  # one picture; nothing is written
        choices = await domains.choices(c, now, outside=True)
        tree = await domains.tree(c)
    v = Ctx(db, state, ctx, cookie, now, ZoneInfo(timefmt.zone_of(state.settings)), h, [], [], choices, tree, await home._agent_info(db))  # fmt: skip
    v.open = list(await projects.list_projects(db))
    if await board_mode(db, state.settings.board) == "on":
        v.board = await board_view.needs(state.board, now, timedelta(days=7))
    v.rows = await needs(v)
    return v


def _who(agent: str) -> str:
    return "You" if agent == domains.ME else clean(agent, 60) or "Nobody yet"


async def crew(project: Any, v: Ctx) -> list[dict[str, Any]]:
    out = []
    for m in await projects.crew(v.db, project):
        out.append(
            {"name": clean(m.name, 60), "what": clean(m.what, 60), "doing": clean(m.doing, 140), "waiting": m.waiting}
        )  # fmt: skip
    return out


def crew_short(members: list[dict[str, Any]]) -> str:
    """Teams by their name, not every member."""
    names: list[str] = []
    for m in members:
        word = m["name"] if m["what"] in ("Agent", "") else m["what"]
        if word not in names:
            names.append(word)
    return people(names)


async def _ask_rows(v: Ctx) -> dict[str, Any]:
    rows = await v.db.fetchall(
        "SELECT id, asker_id, deadline, created_at, default_option FROM owner_asks"
        " WHERE answered_at IS NULL OR late_at IS NOT NULL ORDER BY created_at DESC LIMIT 100"
    )
    return {r["id"]: r for r in rows}


async def _task_goals(v: Ctx, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    marks = ",".join("?" * len(ids))
    rows = await v.db.fetchall(
        f"SELECT message_id, goal_id FROM tasks WHERE message_id IN ({marks})", tuple(ids)
    )
    return {r["message_id"]: r["goal_id"] for r in rows if r["goal_id"]}


def _question(r: dict[str, Any]) -> str:
    """The row's title is the question, never only a name."""
    if r["type"] == "task":
        if r["kind"] == "review":
            return f"Is “{r['title']}” ready?"
        if r["kind"] == "answer":
            why = r["why"]
            return why if "?" in why else f"What should happen with “{r['title']}”?"
    return r["title"]


def _asked_below(r: dict[str, Any], unowned: set[str]) -> bool:
    """A "nobody can take it" card of a project that has its own "Who should take it?" row."""
    words = f"{r.get('title', '')} {r.get('message', '')}"
    return (r["key"].split(":") + [""])[1] in unowned and (
        "nobody can take it" in words or "waiting for a holder of" in words
    )


async def needs(v: Ctx) -> list[dict[str, Any]]:
    card = v.h["needs"]["card"]
    asked = await _ask_rows(v)
    goals = await _task_goals(v, [r["task_id"] for r in card["rows"] if r["task_id"]])
    by_id = {p.id: p for p in v.open}
    out: list[dict[str, Any]] = []
    unowned = {p.id for p in v.open if not p.owners and p.state == "open"}
    for r in card["rows"]:
        if r["type"] == "directive" and _asked_below(r, unowned):
            continue  # a project nobody owns is asked about once, as "Who should take it?" (Routing)
        kind = {"review": "Review", "answer": "Answer", "do": "Do"}[r["kind"]]
        project = None
        deadline = None
        ask_id = ""
        by = r["from_name"]
        if r["type"] == "task":
            project = await _project(v, goals.get(r["task_id"]), by_id)
        elif r["type"] == "ask":
            ask_id = r["key"][4:]
            project = await asks.project_of(v.db, ask_id)
            detail = await asks.details(v.db, ask_id)
            kind = KIND_WORDS.get(detail.kind, "Decide")
            by = home.friendly_name(r["ask"]["from"], v.agents.get(r["ask"]["from"]))
            row = asked.get(ask_id)
            if row and not r["ask"].get("late"):
                deadline = row["deadline"]
        elif r["type"] == "directive":
            project = await _project(v, (r["key"].split(":") + [""])[1], by_id)
        if project is not None and loose(project):
            name = "No project yet"
        else:
            name = clean(project.name, 120) if project else ""
        members = await crew(project, v) if project else []
        who = crew_short(members) or by or ("Nobody yet" if project else "")
        when_due = due(project.due_at, v) if project and project.due_at else due(deadline, v)
        out.append(
            {
                "key": r["key"], "id": slug(r["key"]), "kind": kind, "tone": TONES[kind], "title": _question(r),
                "project": project, "project_name": name, "who": who, "due": when_due, "since": r["since"],
                "row": r, "ask_id": ask_id, "button": "See steps" if kind == "Do" else kind, "passed": r.get("passed"),
            }
        )  # fmt: skip
    out += _board_rows(v)
    for p in v.open:
        if p.owners or p.state != "open":
            continue
        out.append(
            {
                "key": f"assign:{p.id}", "id": slug(f"assign:{p.id}"), "kind": "Assign", "tone": "warn",
                "title": f"Who should take “{clean(p.name, 100)}”?",
                "project": p, "project_name": "No project yet" if loose(p) else clean(p.name, 120),
                "who": "Nobody yet", "due": due(p.due_at, v), "since": p.created_at, "row": None, "ask_id": "",
                "button": "Assign", "menu": owner_menu(f"as-{p.id}", p, v, target="#hx-root"),
            }
        )  # fmt: skip
    out.sort(key=lambda r: r["since"] or "9999")  # oldest first
    for r in out:
        if r["row"]:
            at = await needs_sent.of(v.db, r["row"])
        else:  # a fact question has no "since" (it keeps its place, last), but it has a time
            at = r["since"] or r.get("board", {}).get("asked_at")
        r["sent"] = timefmt.at12(at)
    # a login that ended stops everything behind it: first. Then a chat that waits for a name.
    return await _signins(v) + await _connects(v) + await _name_rows(v) + out


async def _signins(v: Ctx) -> list[dict[str, Any]]:
    """SIGNIN-FROM-HUB: one row per account that is signed out or due. It leads to the "Claude accounts" block."""
    return [
        {
            "key": f"signin:{a['host']}:{a['label']}", "id": slug(f"signin:{a['host']}:{a['label']}"),
            "kind": "Sign in", "tone": "warn" if a["signed_in"] else "bad",
            "title": f"{a['name']}: {'the sign-in ends soon' if a['signed_in'] else 'not signed in'}",
            "project": None, "project_name": "", "who": f"{a['machine']} · {a['says'].split('. ', 1)[-1]}", "due": None, "since": "",
            "row": None, "ask_id": "", "button": "Sign in again", "href": "/dashboard/setup#claude-accounts",
            "sent": "",
        }
        for a in await claude_view.waiting(v.db, v.state, v.now)
    ]  # fmt: skip


async def _connects(v: Ctx) -> list[dict[str, Any]]:
    """A chat app that asks to connect waits for his Approve until it runs out. ONE row however many ask: anyone who reaches the
    public address can ask, and must not be able to fill Home."""
    rows = await v.db.fetchall(
        "SELECT id, redirect_uri, created_at FROM oauth_requests WHERE status='pending' AND expires_at>? ORDER BY created_at",
        (now(),),
    )
    if not rows:
        return []
    r = rows[-1]
    where = clean(urlsplit(r["redirect_uri"]).hostname or "an app", 60)
    return [
        {
            "key": "connect:pending", "id": slug("connect:pending"), "kind": "Approve", "tone": "warn",
            "title": f"{where} wants to connect" if len(rows) == 1 else f"{len(rows)} requests to connect wait for you",
            "project": None, "project_name": "", "who": f"code {r['id'][-6:]} · approve or deny it on Security", "due": None,
            "since": r["created_at"], "row": None, "ask_id": "", "button": "Look", "href": "/dashboard/security#oauth-section",
            "sent": timefmt.at12(r["created_at"]),
        }
    ]  # fmt: skip


async def _name_rows(v: Ctx) -> list[dict[str, Any]]:
    """CHAT-NAMES: one row for each chat that asks for a name of its own; its panel has the three taps."""
    if not personas_requests.on():
        return []
    return [
        {
            "key": f"chatname:{r['id']}", "id": slug(f"chatname:{r['id']}"), "kind": "Decide", "tone": TONES["Decide"],
            "title": f"A chat asks for the name “{r['name']}”", "project": None, "project_name": "",
            "who": " · ".join(x for x in (clean(r["door_label"], 60), r["used_before"], "if you do nothing it gets no name") if x), "due": None, "since": r["created_at"],
            "row": None, "ask_id": "", "button": "Decide", "sent": timefmt.at12(r["created_at"]),
            "chatname": {**r, "purpose": clean(r["purpose"], 200), "door_label": clean(r["door_label"], 60)},
        }
        for r in await personas_requests.waiting(v.db)
    ]  # fmt: skip


def _board_rows(v: Ctx) -> list[dict[str, Any]]:
    """The Board's yes-or-no taps and fact questions, as rows like the others."""
    if v.board is None:
        return []
    found = [
        ("tap", "Decide", t, f"{t['act']}: {t['about']}", clean(t["asked_by"], 60), t["asked_at"], due(t["expires_at"], v))
        for t in v.board["taps"]
    ] + [("question", "Answer", q, q["text"], q["by"], "", None) for q in v.board["questions"]]  # fmt: skip
    return [
        {
            "key": f"{what}:{x['id']}", "id": slug(f"{what}:{x['id']}"), "kind": kind, "tone": TONES[kind], "title": title,
            "project": None, "project_name": "", "who": who, "due": until, "since": since, "row": None, "ask_id": "",
            "button": kind, "board": {"what": what, **x},
        }
        for what, kind, x, title, who, since, until in found
    ]  # fmt: skip


async def _project(v: Ctx, pid: str | None, known: dict[str, Any]) -> Any:
    if not pid:
        return None
    return known.get(pid) or await projects.get(v.db, pid)


def project_row(p: Any, v: Ctx) -> dict[str, Any]:
    waits = any(r["project"] and r["project"].id == p.id for r in v.rows)
    if p.state == "done":
        state, tone = "Done", ""
    elif not p.owners:
        state, tone = "Needs an owner", "warn"
    elif waits:
        state, tone = "Waiting for you", "bad"
    elif p.state == "paused":
        state, tone = "Paused", ""
    elif p.tasks_total and p.tasks_done >= p.tasks_total:
        state, tone = "All tasks done", ""  # still open: only he or its owner closes it
    else:
        state, tone = "Working", "go"
    where = clean(p.summary, 100) if p.unclear else clean(p.domain.split(" › ")[-1], 60)
    return {
        "id": p.id, "slug": slug(p.id), "name": clean(p.name, 160), "state": state, "tone": tone,
        "where": where or "No domain", "due": due(p.due_at, v), "done": p.tasks_done, "total": p.tasks_total,
        "menu": owner_menu(f"pj-{p.id}", p, v, target="#hx-root"),
    }  # fmt: skip


def _owned_by(p: Any, key: str) -> bool:
    return any(owners_view.key_of(o) == key for o in p.owners)


def filter_menu(v: Ctx, chosen: str) -> dict[str, Any]:
    active = [p for p in v.open if not loose(p)]
    groups = []
    for title, kind in (("", "me"), ("Agents", "agent"), ("Teams", "team")):
        rows = []
        for c in v.choices:
            if c.kind == kind and c.able:
                key = owners_view.key_of(c)
                rows.append(
                    {"key": key, "name": "You" if kind == "me" else clean(c.name, 60),
                     "n": sum(_owned_by(p, key) for p in active)}
                )  # fmt: skip
        if rows:
            groups.append({"title": title, "rows": rows})
    name = next((r["name"] for g in groups for r in g["rows"] if r["key"] == chosen), "")
    return {"groups": groups, "chosen": chosen if name else "", "name": name, "all": len(active)}


async def _exists(db: Database, table: str) -> bool:
    return bool(
        await db.fetchone("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,))
    )


async def skipped(v: Ctx) -> dict[str, Any]:
    """What the sorter left out today, and how much was private: only if its tables exist."""
    local = v.now.astimezone(v.zone)
    start = local.replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    rows: list[dict[str, str]] = []
    n = private = 0
    if await _exists(v.db, "sort_results"):
        cut = start.isoformat(timespec="seconds").replace("+00:00", "")
        got = await v.db.fetchone(
            "SELECT COUNT(*) AS n FROM sort_results WHERE verdict='skip' AND sorted_at >= ?", (cut,)
        )
        n = got["n"] if got else 0
        for r in await v.db.fetchall(
            "SELECT id, summary, why, sender FROM sort_results WHERE verdict='skip' AND sorted_at >= ?"
            " ORDER BY sorted_at DESC LIMIT 20",
            (cut,),
        ):
            rows.append(
                {"id": r["id"], "what": clean(r["summary"], 160), "why": clean(r["why"], 120), "from": clean(r["sender"], 120)}
            )  # fmt: skip
    if await _exists(v.db, "source_private"):
        got = await v.db.fetchone(
            "SELECT COALESCE(SUM(n),0) AS n FROM source_private WHERE day=?",
            (local.date().isoformat(),),
        )
        private = got["n"] if got else 0
    return {"n": n, "rows": rows, "private": private}


def team_cards(v: Ctx, asked: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """`asked`: the rows that need an answer (HOME-STREAM), so "Waiting for you" follows the same count as the headline."""
    rows = v.rows if asked is None else asked
    waiting = {r["row"]["team"]["id"] for r in rows if r["row"] and r["row"]["team"]}
    out = []
    for t in v.h["teams"]:
        if t["signed_out"] == "all" or (t["signed_out"] and not t["directive"]):
            word, tone = "Signed out", "c-bad"
        elif t["id"] in waiting:
            word, tone = "Waiting for you", "c-warn"
        elif t["status"] == "running":
            word, tone = ("Working", "c-ok") if t["directive"] else ("Idle", "")
        else:
            word, tone = clean(t["status"], 20).capitalize(), ""
        out.append(
            {"name": t["name"], "href": t["href"], "word": word, "tone": tone,
             "project": t["directive"]["title"] if t["directive"] else "No project"}
        )  # fmt: skip
    return out


def _when_word(at: str, all_day: bool, v: Ctx) -> str:
    got = _local(at, v.zone)
    if not got:
        return ""
    word = day_word(got[0], v.now.astimezone(v.zone).date()).capitalize()
    return f"{word}, {timefmt.clock(got[1])}" if got[1] is not None and not all_day else word


def _board_items(v: Ctx) -> list[dict[str, Any]]:
    return [i for g in v.board["items"]["groups"] for i in g["rows"]] if v.board else []


async def coming(v: Ctx) -> list[dict[str, Any]]:
    """Deadlines and what has a start, soonest first. Once the menu is six also the Board's items, each with its panel;
    what has no date comes last."""
    found = [
        {"id": "", "title": clean(e["title"], 120), "at": e["at"], "all_day": e["all_day"], "critical": False}
        for e in await projects.upcoming(v.db, v.now, items=v.board is None)
    ]  # fmt: skip
    found += [
        {"id": i["id"], "title": i["title"] or i["kind"], "at": i["start"] or "", "all_day": i["all_day"], "critical": i["critical"]}
        for i in _board_items(v)
    ]  # fmt: skip
    found.sort(key=lambda e: (not e["at"], e["at"]))
    out: list[dict[str, Any]] = []
    for e in found:
        word = _when_word(e["at"], e["all_day"], v)
        if e["at"] and not word:
            continue
        label = not e["at"] and not any(not x["at"] for x in out)  # said once, above the first
        out.append({**e, "when": word, "label": "No date" if label else ""})
    return out


def item_panel(v: Ctx, item_id: str) -> dict[str, Any]:
    """`_item.html`: one item of "Coming up" with what he can press. `gone` when it is no longer there."""
    i = next((i for i in _board_items(v) if i["id"] == item_id), None)
    if i is None:
        return {"gone": True}
    return {
        "gone": False,
        "i": i,
        "when": _when_word(i["start"] or "", i["all_day"], v) or "No date",
    }


async def body(v: Ctx, *, owner: str = "") -> dict[str, Any]:
    """`_body.html`: everything under the command bar."""
    filt = filter_menu(v, owner)
    owner = filt["chosen"]
    shown = [p for p in v.open if not owner or _owned_by(p, owner)]
    done = [p for p in await projects.list_projects(v.db, done=True) if p.state == "done"]
    local = v.now.astimezone(v.zone)
    hello = next((w for upto, w in GREETINGS if local.hour < upto), "Good evening")
    return {
        "date": f"{local:%A}, {local:%B} {local.day}",
        "greeting": f"{hello}, Ayman",
        "needs": v.rows,
        "sections": blocker_pass.sections(v.rows)[0],
        "later": blocker_pass.sections(v.rows)[1],
        "being_tried": sum(
            1 for x in (await blocker_pass.shown(v.db)).values() if x["state"] == "trying"
        ),
        # an unanswered question is never swept away with the rest: it has its own Dismiss
        "dismissable": [
            r["row"]
            for r in v.rows
            if r["row"] and not (r["row"]["type"] == "ask" and not r["row"]["ask"].get("late"))
        ],
        "card": v.h["needs"]["card"],
        "hidden": v.h["needs"]["hidden"],
        "setup": v.h["needs"]["setup"],
        "projects": [project_row(p, v) for p in shown if p.state != "done" and not loose(p)],
        "done": [project_row(p, v) for p in done if not owner or _owned_by(p, owner)],
        "loose": [
            {
                "id": t.id,
                "title": clean(t.title, 160),
                "who": _who(t.who),
                "stage": t.stage,
                "team": t.team,
            }
            for t in await projects.loose_tasks(v.db)
        ],
        "filter": filt,
        "teams": team_cards(v),
        "coming": await coming(v),
        "plan": v.h["plan"],
        "skipped": await skipped(v),
        "owner": owner,
        "count": len(v.rows),
    }


# ---------------------------------------------------------------------------------------------- the panels
def _said_by(by: str) -> str:
    """Whose words a summary is, when they are not his."""
    if by in ("", domains.ME):
        return ""
    return "Haiku, the sorter" if by == projects.SORTER else clean(by, 60)


def _project_card(p: Any, v: Ctx) -> dict[str, Any]:
    return {
        "id": p.id, "name": "No project yet" if loose(p) else clean(p.name, 160),
        "domain": clean(p.domain, 130) or "No domain", "summary": clean(p.summary, 600), "summary_by": _said_by(p.summary_by),
        "done_when": "" if loose(p) else clean(p.done_when, 600), "done": p.tasks_done, "total": p.tasks_total,
        "link": not loose(p),
    }  # fmt: skip


def _links(urls: Sequence[str]) -> list[dict[str, str]]:
    """What a link says is where it goes: an agent gives the address only, never the words on it."""
    out = []
    for url in urls:
        href = safe_link(url)
        word = url.removeprefix("https://") if url.startswith("https://") else url
        out.append({"label": clean(word, 80), "href": href})
    return out


def _lines(text: str, limit: int) -> str:
    """Peer text kept in lines, hidden characters shown, capped."""
    out = "\n".join(reveal(x).rstrip() for x in (text or "").splitlines()).strip()
    return out if len(out) <= limit else out[: limit - 1] + "…"


async def ask_panel(v: Ctx, key: str) -> dict[str, Any]:
    """`_ask.html`: the request, in the order Ayman reads it. `gone` when it is no longer waiting."""
    item = next((r for r in v.rows if r["key"] == key), None)
    if item is None:
        return {"gone": True}
    if item.get("chatname"):
        return {"gone": False, "item": item, "chatname": item["chatname"]}
    if item.get("board"):
        return {
            "gone": False,
            "item": item,
            "board": item["board"],
            "facts_on": bool(v.board and v.board["facts_on"]),
        }
    r, p = item["row"], item["project"]
    out: dict[str, Any] = {
        "gone": False, "item": item, "row": r, "project": _project_card(p, v) if p else None,
        "crew": await crew(p, v) if p else [], "points": [], "quote": None, "links": [], "look": [], "steps": [],
        "choices": [], "otherwise": "", "from": "", "at": "", "details_by": "", "had": "",
    }  # fmt: skip
    if r is None:  # assign
        dom = domain_of(p.domain_id, v)
        offered = list(dom.owners) if dom else []
        if p.unclear and not offered:
            for gid in p.guesses:
                guess = domain_of(gid, v)
                offered += [o for o in (guess.owners if guess else ()) if o not in offered]
        give = []
        for o in offered[:6]:
            if o.kind == "me":
                give.append({"key": "me:ayman", "name": "You", "why": "You keep it yourself."})
                continue
            name = owner_names([o], v)[0]
            where = dom.name if dom and o in dom.owners else next(
                (d.name for g in p.guesses if (d := domain_of(g, v)) and o in d.owners), ""
            )  # fmt: skip
            give.append(
                {"key": owners_view.key_of(o), "name": name, "why": f"Owns {clean(where, 60)}." if where else ""}
            )  # fmt: skip
        out["choices"] = give
        out["from"] = "Haiku, the sorter" if p.found_by == "sorter" else ""
        out["at"] = when(p.created_at, v)
        out["points"] = [clean(x, 200) for x in (p.why,) if x]
        if p.guesses:
            names = [clean(d.path, 60) for g in p.guesses if (d := domain_of(g, v))]
            if names:
                out["points"].append(f"It could be {' or '.join(names)}.")
        out["menu"] = owner_menu(f"pa-{p.id}", p, v, target="#hx-panel", panel="ask")
        out["otherwise"] = "Nobody starts on it."
        return out
    out["from"] = r["from_name"]
    out["at"] = when(r["since"], v)
    if r["type"] == "ask":
        ask = r["ask"]
        row = (await _ask_rows(v)).get(item["ask_id"])
        out["from"] = home.friendly_name(ask["from"], v.agents.get(ask["from"]))
        detail = await asks.details(v.db, item["ask_id"])
        out["details_by"] = out["from"]
        out["points"] = [clean(x, 200) for x in detail.points]
        out["links"] = _links(detail.links)
        out["steps"] = [clean(x, 300) for x in detail.steps]
        out["look"] = [clean(x, 200) for x in detail.look]
        if ask.get("late"):
            out["late"] = ask["late"]
        else:
            effects = list(detail.effects)
            out["choices"] = [
                {"n": n, "name": o, "why": clean(effects[n], 140) if n < len(effects) else ""}
                for n, o in enumerate(ask["options"])
            ]
            at = ask["deadline"]
            default = f"“{ask['default']}” applies at {at}."
            own = clean(detail.otherwise, 300)
            out["otherwise"] = f"{own} {default}" if own else default
            out["at"] = when(row["created_at"], v) if row else out["at"]
            if ask.get("card"):
                out["points"].append(f"A task waits for this: “{ask['card']}”.")
        if not p:
            out["crew"] = [
                {"name": out["from"], "what": "", "doing": "Asked you this", "waiting": True}
            ]
    elif r["type"] == "task":
        if r["message"]:
            out["quote"] = {"from": r["from_name"], "text": r["message"]}
        if r["kind"] == "review":
            out["choices"] = [
                {"action": "approve", "name": "Approve", "why": "The task is finished."},
                {"action": "changes", "name": "Send back", "why": "It goes back to them with your note."},
            ]  # fmt: skip
            out["otherwise"] = "It waits for your review."
        elif r["kind"] == "answer":
            out["choices"] = [
                {"action": "answer", "name": "Send answer", "why": "They go on with what you wrote."}
            ]  # fmt: skip
            out["otherwise"] = "The task waits for your answer."
        else:
            out["choices"] = [
                {"action": "done", "name": "I did it", "why": "They go on with the task."}
            ]  # fmt: skip
            out["otherwise"] = "The task waits until you do it."
        if r.get("passed") and r["blocked"]:
            out["choices"].append(
                {
                    "action": "not_needed",
                    "name": "Not needed",
                    "why": "The wait ends and they are told.",
                }
            )
            if r["passed"]["tried"]:
                out["points"] = [*out.get("points", []), clean(r["passed"]["tried"], 200)]
        if not p and not out["crew"]:
            out["crew"] = [
                {"name": r["from_name"], "what": "", "doing": "Waiting for you", "waiting": True}
            ]
    else:  # messages from an agent, or a directive that waits
        if r["message"]:
            out["quote"] = {"from": r["from_name"] or "The hub", "text": _lines(r["message"], 900)}
        out["otherwise"] = "It stays here until you answer or dismiss it."
        if not p and r["from_name"]:
            out["crew"] = [
                {"name": r["from_name"], "what": "", "doing": "Wrote to you", "waiting": True}
            ]
    return out


def agent_of(key: str) -> str:
    return key[6:] if key.startswith("agent:") else ""


async def project_panel(v: Ctx, pid: str, tab: str) -> dict[str, Any]:
    p = await projects.get(v.db, pid)
    if p is None:
        return {"gone": True}
    tab = tab if tab in dict(TABS) else "tasks"
    members = await crew(p, v)
    names = owner_names(p.owners, v)
    paths = [{"id": d.id, "name": clean(d.path, 130)} for d in v.tree]
    due_at = _local(p.due_at, v.zone)
    today = v.now.astimezone(v.zone).date()
    found = p.found_by or ""
    out: dict[str, Any] = {
        "gone": False, "id": p.id, "name": clean(p.name, 160), "tab": tab, "tabs": TABS, "done": p.tasks_done,
        "total": p.tasks_total, "is_done": p.state == "done",
        "waiting": [r for r in v.rows if r["project"] and r["project"].id == p.id],
        "menu": owner_menu(f"pp-{p.id}", p, v, target="#hx-panel", panel=tab),
        "working": crew_short(members) or "Nobody yet", "crew": members, "domain_id": p.domain_id or "",
        "domains": paths, "deadline": day_word(due_at[0], today).capitalize() if due_at else "None",
        "done_when": clean(p.done_when, 2000) or "Not set",
        "why": clean(p.why_full, 2000) or ("You started it." if found in ("", "ayman") else f"From {clean(found, 60)}."),
        "summary": clean(p.summary_full, 2000),
        "summary_by": _said_by(p.summary_by),
        "stop": names[0] if names and p.owners[0].kind != "me" else "", "lead": names[0] if names else "",
    }  # fmt: skip
    if tab == "tasks":
        out["tasks"] = [
            {
                "id": t.id,
                "title": clean(t.title, 200),
                "who": _who(t.who),
                "stage": t.stage,
                "team": t.team,
            }
            for t in await projects.tasks(v.db, pid)
        ]
    elif tab == "files":
        out["files"] = [
            {
                "name": clean(f["name"], 160),
                "href": f"/dashboard/work/directives/{p.id}/files/{f['id']}",
            }
            for f in await directive_files.listing(v.db, pid)
        ] + [
            {"name": clean(name, 160), "task": clean(title, 200), "href": f"/dashboard/attachments/{aid}"}
            for aid, name, title in await projects.task_files(v.db, pid)
        ]  # fmt: skip
    elif tab == "messages":
        out["things"] = await things(v, pid)
        out["chat"] = await chat_with(v, p)
    else:
        out["history"] = [
            {
                "when": when(e.at, v),
                "by": "You" if e.by == "ayman" else clean(e.by, 60),
                "text": clean(e.text, 300),
            }
            for e in await projects.history(v.db, pid)
        ]
    return out


async def things(v: Ctx, pid: str) -> list[dict[str, str]]:
    """The one-line summaries of the messages that belong to the project: outside words."""
    if not await _exists(v.db, "project_things"):
        return []
    rows = await v.db.fetchall(
        "SELECT line, at FROM project_things WHERE goal_id=? ORDER BY at DESC LIMIT 20", (pid,)
    )
    return [{"line": clean(r["line"], 200), "when": when(r["at"], v)} for r in rows]


async def chat_with(v: Ctx, p: Any) -> dict[str, Any] | None:
    """The last lines of his chat with the lead, when the lead is one agent or a team with a lead."""
    lead = p.owners[0] if p.owners else None
    if lead is None or lead.kind == "me":
        return None
    agent = lead.id
    if lead.kind == "team":
        row = await v.db.fetchone("SELECT lead_agent_id FROM teams WHERE id=?", (lead.id,))
        agent = row["lead_agent_id"] if row else None
    if not agent:
        return None
    from hub.rooms.service import dm_room_id

    room = dm_room_id(v.ctx.agent_id, agent)
    rows = await v.db.fetchall(
        "SELECT sender_id, body, created_at FROM messages WHERE room_id=? AND kind='text' ORDER BY seq DESC LIMIT 6",
        (room,),
    )
    name = owner_names([lead], v)[0]
    return {
        "name": name,
        "href": f"/dashboard/channels/{room}" if rows else "",
        "lines": [
            {"mine": r["sender_id"] == v.ctx.agent_id, "text": _lines(r["body"], 500), "when": when(r["created_at"], v),
             "who": "You" if r["sender_id"] == v.ctx.agent_id else name}
            for r in reversed(rows)
        ],
    }  # fmt: skip


def new_panel(v: Ctx, typed: dict[str, str] | None = None) -> dict[str, Any]:
    owners = [
        g for g in owners_view.sections(v.choices) if g["title"]
    ]  # "You" stands in the template itself
    return {
        "domains": [{"id": d.id, "name": clean(d.path, 130)} for d in v.tree],
        "owners": owners,
        "typed": typed or {},
    }
