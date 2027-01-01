"""WIDGET-ACCESS: what a connector Ayman trusts may read for the widgets on his phone: what needs him, and what is left of the two
Claude plans. Read only, plain values, nothing an app could take for an instruction. "Needs you" is Home's own list, cut by the
same rule as the morning message (hub/console/answerable), so the numbers agree. A failure raises: never an empty list."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.console import answerable, needs_card
from hub.console.agents_router import TAILNET_MCP
from hub.db.conn import Database
from hub.delivery import plan
from hub.delivery.morning import plain, short
from hub.messages import system_posts

BASE = TAILNET_MCP.removesuffix("/mcp")  # reachable on the tailnet only
ITEMS, TITLE, TEXT = 20, 30, 300
OLD = timedelta(hours=24)  # waiting this long is for today
SECOND_NEEDS = "no reading from the second Claude account yet: a session on it has to report its status-line numbers to the hub"


def _local(at: str | None) -> str | None:
    """The hub's UTC stamp as ISO 8601 with this machine's offset."""
    if not at:
        return None
    return plan._t(at).astimezone().isoformat(timespec="seconds")  # noqa: SLF001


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


async def _item(db: Database, row: dict[str, Any], now: datetime) -> tuple[tuple, dict[str, Any]]:
    ask = row.get("ask") or {}
    title = plain(row["title"])
    stops = bool(row.get("blocked") or ask.get("card"))
    question = ask.get("question") or (
        row["why"] if row["type"] == "task" and row.get("blocked") else title
    )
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
        "question": _cut(plain(question)),
        "suggested_answer": _cut(ask["default"]) if ask.get("default") else None,
        "project": row["team"]["name"] if row.get("team") else None,
        "blocks": _cut(ask["card"] if ask.get("card") else title, 80) if stops else None,
        "urgency": urgency,
        "waiting_since": _local(since),
        "deadline": _local(due),
        "link": BASE + href if href.startswith("/") else None,
    }
    # work stopped because of him first, then the nearest deadline, then the longest wait
    return (not stops, due or "9999", since or "9999"), item


async def needs(db: Database, state: Any, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    card = await needs_card.build(db, state, system_posts.OWNER, now)
    found = await answerable.split(db, system_posts.OWNER, card["rows"])
    ranked = sorted([await _item(db, row, now) for row in found.answer], key=lambda x: x[0])
    return {
        "generated_at": now.astimezone().isoformat(timespec="seconds"),
        "count": len(ranked),
        "items": [item for _, item in ranked[:ITEMS]],
    }


async def _plan(db: Database, account: str, label: str, now: datetime) -> dict[str, Any]:
    rows = await db.fetchall(plan._READINGS, (account,))  # noqa: SLF001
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
    other = next((r["account"] for r in heard if r["account"] != plan.DEFAULT_ACCOUNT), None)
    main = any(r["account"] == plan.DEFAULT_ACCOUNT for r in heard)
    out = [
        await _plan(db, plan.DEFAULT_ACCOUNT, "Main plan", now)
        if main
        else {"label": "Main plan", "measured": False, "needs": "no reading from it yet"},
        await _plan(db, other, "Second plan", now)
        if other
        else {"label": "Second plan", "measured": False, "needs": SECOND_NEEDS},
    ]
    return {"generated_at": now.astimezone().isoformat(timespec="seconds"), "plans": out}
