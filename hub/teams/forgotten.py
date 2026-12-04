"""HUB-WAIT-METRICS 3 + CARD-TRUTH B7: a card in progress that nobody is working on, and a card in review that nobody answers, are told
to the team's lead, once, then again every REPEAT_S. Every team (adopted ones too) and the lead's OWN cards as well (the lead is told
about his own: nobody else would be).

Forgotten = a card in `working`, not blocked, not touched (tasks.updated_at) for FORGOTTEN_S, whose assignee shows no sign of
life (receipts.activity_at) for as long AND is idle now (no open turn). A card whose assignee is busy on something else is the
other case (hygiene: the stale-while-active violation). The line is a DM from `system` to the lead about their own team's
cards: ids only (card, assignee, hours), never a title. Done once per card until REPEAT_S has passed; a card that moves, or whose
assignee comes back, stops being flagged."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database
from hub.delivery import receipts
from hub.messages import system_posts

FORGOTTEN_S = 3 * 3600
REPEAT_S = 12 * 3600
KEY = "forgotten:"


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _t(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


async def scan(db: Database, at: datetime) -> list[dict[str, Any]]:
    cut = _iso(at - timedelta(seconds=FORGOTTEN_S))
    rows = await db.fetchall(
        "SELECT t.message_id AS id, t.team_id, t.assignee_id, t.updated_at, m.lead_agent_id AS lead FROM tasks t JOIN teams m ON m.id=t.team_id"
        " WHERE t.state='working' AND t.assignee_id IS NOT NULL AND t.updated_at < ? AND m.status IN ('running','paused')"
        " AND m.lead_agent_id IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
        " ORDER BY t.updated_at",
        (cut,),
    )
    out = []
    for r in rows:
        who = r["assignee_id"]
        if await db.fetchone(
            "SELECT 1 FROM agent_turns WHERE agent_id=? AND ended_at IS NULL", (who,)
        ):
            continue  # in a turn right now
        if (await receipts.activity_at(db, who)) >= cut:
            continue
        out.append(dict(r))
    return out


REVIEW_S = 24 * 3600
REVIEW_KEY = "review-waiting:"


async def scan_reviews(db: Database, at: datetime) -> list[dict[str, Any]]:
    """Cards in review for REVIEW_S with no verdict at all (nobody answered, or nobody was asked), in running or paused teams."""
    cut = _iso(at - timedelta(seconds=REVIEW_S))
    rows = await db.fetchall(
        "SELECT t.message_id AS id, t.team_id, t.assignee_id, t.updated_at, m.lead_agent_id AS lead,"
        " (SELECT r.reviewer_id FROM card_reviews r WHERE r.task_id=t.message_id AND r.sha='') AS reviewer"
        " FROM tasks t JOIN teams m ON m.id=t.team_id"
        " WHERE t.state='review' AND t.updated_at < ? AND m.status IN ('running','paused') AND m.lead_agent_id IS NOT NULL"
        " AND NOT EXISTS (SELECT 1 FROM card_reviews r WHERE r.task_id=t.message_id AND r.verdict IS NOT NULL)"
        " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
        " ORDER BY t.updated_at",
        (cut,),
    )
    return [dict(r) for r in rows]


async def _tell(
    db: Database, state: Any, at: datetime, key: str, lead: str, text: str, data: dict[str, Any]
) -> bool:
    """One DM to the lead, at most once per REPEAT_S for this key (hub_state, written in the same transaction as the DM)."""
    last = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    if last and at.timestamp() - _t(last["value"]) < REPEAT_S:
        return False
    async with db.write() as c:
        room, seq = await system_posts.insert_agent(c, lead, text, data)
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, _iso(at), _iso(at)),
        )
    notifier = getattr(state, "notifier", None)
    if notifier is not None and seq is not None:
        await notifier.publish(room, seq, [lead])
    return True


async def sweep(db: Database, state: Any, at: datetime | None = None) -> list[str]:
    """Flag what is forgotten (a card in progress nobody works on) or unanswered (a card in review with no verdict for REPEAT-able 24 h)
    and not yet flagged. Returns the card ids flagged. Ids only in every line: card, assignee, reviewer, hours."""
    at = at or datetime.now(UTC)
    flagged = []
    for r in await scan(db, at):
        hours = int((at.timestamp() - _t(r["updated_at"])) // 3600)
        if r["assignee_id"] == r["lead"]:
            text = (
                f"Forgotten card {r['id']}: yours, in progress, no activity on it for {hours} h and you are idle. "
                "Move it, say what it waits for (block it), or hand it on."
            )
        else:
            text = (
                f"Forgotten card {r['id']}: assigned to {r['assignee_id']}, in progress, no activity on it for {hours} h and "
                f"{r['assignee_id']} is idle. Ask them for the state, move it, or reassign it."
            )
        data = {"kind": "forgotten_card", "card": r["id"], "assignee": r["assignee_id"]}
        if await _tell(db, state, at, KEY + r["id"], r["lead"], text, data):
            flagged.append(r["id"])
    for r in await scan_reviews(db, at):
        hours = int((at.timestamp() - _t(r["updated_at"])) // 3600)
        who = (
            f"{r['reviewer']} was asked and has not answered"
            if r["reviewer"]
            else "no reviewer is named: name one"
        )
        text = f"Review waiting: card {r['id']} (author {r['assignee_id'] or 'nobody'}) has been in review for {hours} h with no verdict; {who}."
        data = {"kind": "review_waiting", "card": r["id"], "reviewer": r["reviewer"]}
        if await _tell(db, state, at, REVIEW_KEY + r["id"], r["lead"], text, data):
            flagged.append(r["id"])
    return flagged
