"""HOME-STREAM: Home on the computer, the day from left to right. One lane per project, its history from the audit log in plain words,
and at "Now" what waits for Ayman, in the order of Needs you. Only recorded events are shown; nothing is invented."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Any

from hub.console import answerable
from hub.console.text import clean
from hub.db.conn import Database
from hub.db.util import now

HOURS = 10  # how far back the lanes go
EVENTS_MAX = 400  # newest first: a busy day loses its oldest dots, not its newest
LANE_EVENTS_MAX = 24
TITLE = 60
NOWHERE = ""  # the lane of what belongs to no project
STYLE_KEY = "home_style"  # hub_state: "old" = the Home as it was; anything else = the stream. One press goes back
PHONE_KEY = "home_phone"  # the four screens of a phone; "old" = the phone Home before them
NUMBERS = ("No", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten")


def headline(n: int) -> str:
    if not n:
        return "Everything flows."
    count = NUMBERS[n] if n < len(NUMBERS) else str(n)
    return f"{count} thing{' stands' if n == 1 else 's stand'} still until you answer."


def said(action: str, detail: dict[str, Any], title: str) -> str:
    """One step in plain words, or "" for a step that says nothing to him."""
    if detail.get("ok") is False:
        return ""
    t = f"“{title}”"
    if action == "task.review.verdict":
        return (
            f"{t} approved" if detail.get("verdict") == "APPROVE" else ""
        )  # changes show as sent back
    to, was = detail.get("to"), detail.get("from")
    if to == "review":
        return f"{t} sent for review"
    if to == "completed" or to == "complete":
        return f"Finished {t}"
    if to == "working":
        if was == "submitted":
            return f"Started {t}"
        return f"{t} sent back for changes" if was == "review" else f"{t} picked up again"
    return ""


async def events(
    db: Database, project_ids: list[str], at: datetime
) -> dict[str, list[dict[str, Any]]]:
    """project id -> its steps of the last HOURS, oldest first: {t: minutes before now (negative), text}."""
    if not project_ids:
        return {}
    since = (at - timedelta(hours=HOURS)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    marks = ",".join("?" * len(project_ids))
    rows = await db.fetchall(
        "SELECT a.at, a.action, a.detail, a.target, t.goal_id, COALESCE(t.title, substr(m.body, 1, 200)) AS title FROM audit_log a"
        " JOIN tasks t ON t.message_id=a.target JOIN messages m ON m.id=t.message_id"
        " WHERE a.at >= ? AND a.action IN ('task.stage','task.review.verdict')"
        f" AND t.goal_id IN ({marks}) ORDER BY a.at DESC, a.id DESC LIMIT ?",
        (since, *project_ids, EVENTS_MAX),
    )
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        try:
            detail = json.loads(r["detail"] or "{}")
        except ValueError:
            continue
        words = said(r["action"], detail, clean((r["title"] or "").split("\n")[0], TITLE))
        lane = out.setdefault(r["goal_id"], [])
        if words and len(lane) < LANE_EVENTS_MAX:
            then = datetime.fromisoformat(r["at"].replace("Z", "+00:00"))
            lane.insert(
                0,
                {
                    "t": min(0, round((then - at).total_seconds() / 60)),
                    "text": words,
                    "card": r["target"],
                },
            )
    return out


async def at_work(db: Database, project_ids: list[str]) -> dict[str, int]:
    """project id -> cards being worked on now (a blocked one is not)."""
    if not project_ids:
        return {}
    marks = ",".join("?" * len(project_ids))
    rows = await db.fetchall(
        f"SELECT t.goal_id, COUNT(*) AS n FROM tasks t WHERE t.state='working' AND t.goal_id IN ({marks})"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL) GROUP BY 1",
        tuple(project_ids),
    )
    return {r["goal_id"]: r["n"] for r in rows}


async def on(db: Database, key: str = STYLE_KEY) -> bool:
    """On unless he went back to the old one."""
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    return row is None or row["value"] != "old"


async def choose(db: Database, stream: bool, key: str = STYLE_KEY) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, "stream" if stream else "old", now()),
        )


def words(text: str) -> str:
    """A message as the title of a question: no address, no list mark."""
    return re.sub(r":?\s+[-*•]\s+", ": ", re.sub(r":?\s*https?://\S+", "", text)).strip(" :")


_SOURCE = re.compile(r"\s*\((?:spec|see|ref|doc|card)s?\b[^()]*\)", re.I)


def tidy(text: str) -> str:
    """Without "(spec: docs/x.md)" and the like: where it is written down is not what it is."""
    return _SOURCE.sub("", text)


def minutes(at: datetime, since: str | None) -> int:
    """How long ago, in minutes; 0 when it is not written down."""
    if not since:
        return 0
    try:
        then = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError:
        return 0
    return max(0, round((at - then).total_seconds() / 60))


def under(row: dict[str, Any], at: datetime) -> str:
    """The small line under a question: when it is due, else how long it has waited."""
    if row.get("due"):
        return f"due {row['due']['word']}"
    m = minutes(at, row.get("since"))
    if not m:
        return str(row.get("kind") or "")
    n, unit = (m, "min") if m < 60 else (round(m / 60), "hour") if m < 2880 else (m // 1440, "day")
    return f"waiting {n} {unit}{'' if unit == 'min' or n == 1 else 's'}"


async def deck(
    db: Database, owner: str, rows: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """(what can be answered, in the order of Needs you; the rows that are only to read; unread messages that ask nothing)."""
    found = await answerable.split(db, owner, [r["row"] for r in rows if r["row"]])
    titles = {x["key"]: x["title"] for x in found.answer}
    ask, read = [], []
    for r in rows:
        if not r["row"]:  # an "Assign", a sign-in, a yes-or-no tap: each is a thing to do
            ask.append(r)
        elif r["row"]["key"] in titles:
            own = r["row"].get("type") == "agent"  # a chat row is titled by what is asked in it
            ask.append(
                r | {"title": words(answerable.question_of(titles[r["row"]["key"]]))} if own else r
            )
        else:
            read.append(r)
    return ask, read, found.to_read


async def build(
    db: Database, owner: str, rows: list[dict[str, Any]], projects: list[Any], at: datetime
) -> dict[str, Any]:
    """`rows` = home_next_view.needs(), `projects` = the open ones. Lanes with a question come first, in the order of Needs you,
    then those that moved last."""
    ask, read, to_read = await deck(db, owner, rows)
    ids = [p.id for p in projects]
    history, working = await events(db, ids, at), await at_work(db, ids)
    gates: dict[str, list[dict[str, Any]]] = {}
    for r in ask:
        pid = r["project"].id if r["project"] and r["project"].id in ids else NOWHERE
        gates.setdefault(pid, []).append(r | {"title": tidy(r["title"]), "under": under(r, at)})
    lanes = []
    for pid, name in [(p.id, tidy(clean(p.name, 100))) for p in projects] + (
        [(NOWHERE, "Not in a project")] if NOWHERE in gates else []
    ):
        mine, n, steps = gates.get(pid, []), working.get(pid, 0), history.get(pid, [])
        status = "waits for you" if mine else f"{n} at work" if n else "resting"
        lanes.append(
            {
                "id": pid,
                "name": name,
                "status": status,
                "working": n,
                "events": steps,
                "gates": mine,
            }
        )
    order = list(gates)  # the order the questions came in
    lanes.sort(
        key=lambda x: (
            (0, order.index(x["id"]), 0)
            if x["gates"]
            else (1, 0, -(x["events"][-1]["t"] if x["events"] else -HOURS * 60))
        )
    )
    for lane in lanes:
        lane["start"] = lane["events"][0]["t"] if lane["events"] else 0
        # a question with no recent step still has its band: amber, since it waits (from the left edge when that is long ago)
        lane["hold"] = bool(lane["gates"]) and not lane["events"]
        if lane["hold"]:
            waited = max(minutes(at, r.get("since")) for r in lane["gates"])
            lane["start"] = -min(waited or HOURS * 60, HOURS * 60)
    return {
        "headline": headline(len(ask)),
        "count": len(ask),
        "lanes": lanes,
        "to_read": to_read,
        "read": read,
        "ask": ask,
        "hours": HOURS,
    }


def ago(minutes_past: int) -> str:
    m = -minutes_past
    return "just now" if m < 1 else f"{m} min ago" if m < 60 else f"{round(m / 60)} h ago"


def phone(b: dict[str, Any]) -> dict[str, Any]:
    """HOME-PHONE: the same stream, cut for the four screens of a phone. The cards come in the order of Needs you; two small
    lanes, those that wait first; the day's steps, newest first."""
    st = b["stream"]
    cards = [
        {"key": r["key"], "title": r["title"], "under": r["under"]}
        for lane in st["lanes"]
        for r in lane["gates"]
    ]
    order = {r["key"]: n for n, r in enumerate(st["ask"])}
    cards.sort(key=lambda c: order.get(c["key"], len(order)))
    events: list[dict[str, Any]] = []
    for e in sorted(
        (
            e | {"name": lane["name"], "pid": lane["id"], "ago": ago(e["t"])}
            for lane in st["lanes"]
            for e in lane["events"]
        ),
        key=lambda e: -e["t"],
    ):
        # several steps of one card in a row give one row, its newest; the same words are not said twice
        if events and events[-1]["card"] == e["card"]:
            continue
        if any((x["pid"], x["text"]) == (e["pid"], e["text"]) for x in events):
            continue
        events.append(e)
    n = b.get("count", st["count"])  # the hub's one number, the pad's items too
    # the newest figure there is; an old one is shown dim, "–" only when there never was one
    readings = [
        (bool(p.get("stale")), w["used_pct"])
        for p in b.get("plan") or []
        for w in (p.get("five"), p.get("week"))
        if w and w.get("used_pct") is not None
    ]
    old, pct = min(readings, key=lambda x: x[0]) if readings else (False, None)
    return {
        "cards": cards,
        "say": "All clear"
        if not n
        else f"{NUMBERS[n] if n < len(NUMBERS) else n} need{'s' if n == 1 else ''} you",
        "sub": f"{sum(1 for x in st['lanes'] if x['working'])} projects move without you",
        "lanes": [small_lane(x) for x in st["lanes"][:4]],
        "events": events[:30],
        # furthest first: the soonest stands next to "Now"
        "coming": [
            {"title": e["title"], "at": e["at"]}
            for e in (b.get("coming") or [])
            if e.get("title") and e.get("at")
        ][:3][::-1],
        "plan": round(pct) if pct is not None else "–" if b.get("plan") else None,
        "plan_old": old,
    }


def wave(x0: float, x1: float, amp: int) -> str:
    """A gentle wave from x0 to x1 on the middle line of a small lane."""
    d, x = f"M{x0:.0f} 13", x0
    while x < x1:
        step = min(30, x1 - x)
        d += f" q{step / 2:.0f} {amp} {step:.0f} 0"
        x, amp = x + step, -amp
    return d


def small_lane(x: dict[str, Any]) -> dict[str, Any]:
    """One lane of the phone's small stream, 220 wide: where its steps were, and amber at the end when it waits."""
    now_x = 210.0

    def at(t: int) -> float:
        return max(8.0, now_x + t / (HOURS * 60) * (now_x - 8))

    start = at(x.get("start") or -90)
    return {
        "name": x["name"],
        "waits": bool(x["gates"]),
        "wave1": wave(start, now_x, 7),
        "wave2": wave(start, now_x, -7),
        "tail": wave(max(start, now_x - 70), now_x, 5) if x["gates"] else "",
        "marks": [round(at(e["t"])) for e in x["events"][-8:]],
    }


def likely(x: dict[str, Any], idle: set[str]) -> list[dict[str, str]]:
    """Who could take it, the likeliest first: the drawer's suggestions; with none, the teams, those with nothing to do first.
    `sure`: something speaks for the first one, and only then a screen marks it as the suggestion (the phone and Routing)."""
    if x["choices"]:
        return [c | {"sure": bool(c.get("why"))} for c in x["choices"][:3]]
    teams = [
        {
            "key": value,
            "name": label,
            "why": "A team with nothing to do now." if label in idle else "A team.",
            "sure": label in idle,
        }
        for group in (x.get("menu") or {}).get("groups", [])
        for value, label, able in group["rows"]
        if able and value.startswith("team:")
    ]
    return sorted(teams, key=lambda t: t["name"] not in idle)[:3]
