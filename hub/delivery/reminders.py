"""Does a message that asks somebody to act on a card still ask for something? One answer for the moment it is stored, the moment it rings
and the moment it is read.

A reminder is true when it is written and stays in a queue: unread, held for quiet hours or a usage window, in a bundle, or waiting for its
next ring. Meanwhile the card is finished, canceled, parked, given to somebody else or answered, or its team is archived. Such a message
is OUT OF DATE: it rings nobody (notices.rings_sql, the wake dispatcher, the ladder, Ayman's queue) and whoever reads it is told so on its first line
(`mark`). Nothing is deleted or stored: the card is asked each time, so a card that is taken up again makes a later reminder true.

`ASKS` names each kind of message that asks, and what must be true of a card for the ask to stand. A message about several cards stands
while one of them does. The kind of a message is the hub's own word in its `data` (`alert` for a notice to Ayman); a message that names no
card the hub knows is never out of date."""

from __future__ import annotations

import json
from typing import Any

from hub.db.conn import Database

FINISHED = ("completed", "failed", "canceled")
NAMED = 5  # cards named on that first line
_WAIT = "SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL"
_REVIEW = f"t.state='review' AND NOT EXISTS ({_WAIT})"
_OPEN = "t.state NOT IN ('completed','failed','canceled')"
# the reviewer named now is the one who was asked, has not answered, and (`tip`: a chase names the commit) it is still that commit
_ASKED = (
    f"{_REVIEW} AND EXISTS (SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.sha='' AND v.verdict IS NULL"
    " AND v.reviewer_id=x.addressee) AND (x.tip IS NULL OR x.tip=(SELECT substr(cb.tip, 1, 12) FROM card_branches cb"
    " WHERE cb.task_id=t.message_id ORDER BY cb.updated_at DESC, cb.rowid DESC LIMIT 1))"
)
_WAITS = f"t.state IN ('input_required','review') AND EXISTS ({_WAIT})"
_HELD_WORK = f"t.state IN ('working','input_required') AND t.assignee_id IS NOT NULL AND NOT EXISTS ({_WAIT})"

# over `t`: nobody was asked, and nobody answered; or one of the card's reviewers owes an answer: asked, or handed the work in again after
# their CHANGES, and silent (an APPROVE that a later commit cleared is `moved_tip`'s). `silent` is over `r` (their row)
SILENT = "r.verdict IS NULL AND r.requested_at!=''"
UNANSWERED = (
    f"(EXISTS (SELECT 1 FROM both_card_reviews r WHERE r.task_id=t.message_id AND r.sha='' AND {SILENT}) OR NOT EXISTS"
    " (SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND (v.sha='' OR v.verdict IS NOT NULL)))"
)
_SAYS_OF_TIP = "v.verdict IS NOT NULL AND v.sha!='' AND instr(x.tip, substr(v.sha, 1, 12))=1"
# over `t`: open, outside the backlog, and nobody's
UNHELD = "t.assignee_id IS NULL AND t.state IN ('working','input_required','review')"

# over `t`: it asks for input now
CARD_ASKS = f"(t.state='input_required' OR ({_WAITS}))"
# over `t` (the card) and `x` (the message: addressee, assignee, tip)
ASKS: dict[str, str] = {
    "task_review": _ASKED,
    "verdict_chase": _ASKED,
    "review_waiting": f"{_REVIEW} AND {UNANSWERED}",
    # nobody has judged that tip; or, of two who approved an earlier commit, one has not
    "moved_tip": f"{_REVIEW} AND NOT EXISTS (SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.verdict='CHANGES'"
    f" AND v.sha='') AND (NOT EXISTS (SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND {_SAYS_OF_TIP})"
    " OR EXISTS (SELECT 1 FROM both_card_reviews r WHERE r.task_id=t.message_id AND r.sha!='' AND r.verdict='APPROVE'"
    f" AND NOT EXISTS (SELECT 1 FROM both_card_reviews v WHERE v.task_id=r.task_id AND v.seat=r.seat AND {_SAYS_OF_TIP})))",
    "forgotten_card": f"{_HELD_WORK} AND (x.assignee IS NULL OR t.assignee_id=x.assignee)",
    "stale_active_cards": _HELD_WORK,
    "unheld_cards": UNHELD,
    "backlog_list": "t.state='submitted'",
    "blocked_cards": _WAITS,
    "blocker_passed": _WAITS,
    "pad_waits": "t.state IN ('submitted','review')",
    "task_blocked": _WAITS,
    "needs_you": _WAITS,
    "input_required": f"{_OPEN} AND NOT (t.state='submitted' AND EXISTS ({_WAIT}))",  # the update that says a card waits, for whoever it rings
    "task_sent_back": "t.state='working'",
    "task_unblocked": _OPEN,
    "task_reassigned": _OPEN,
}
_KINDS = ",".join(f"'{k}'" for k in ASKS)
_STANDS = " ".join(f"WHEN '{kind}' THEN ({sql})" for kind, sql in ASKS.items())
# Ayman's own lines carry no kind: "needs-you:<card>" is their alert. An update that says a card waits is one of these too
_KIND = (
    "(CASE WHEN m.data IS NULL OR NOT json_valid(m.data) THEN '' WHEN m.kind='task_update' THEN CASE WHEN"
    " json_extract(m.data,'$.state')='input_required' THEN 'input_required' ELSE '' END WHEN COALESCE(json_extract(m.data,'$.alert'),'') LIKE 'needs-you:%'"
    " THEN 'needs_you' ELSE COALESCE(json_extract(m.data,'$.kind'),'') END)"
)
_CARDS = (
    "json_each(CASE WHEN json_type(m.data,'$.cards')='array' THEN json_extract(m.data,'$.cards') ELSE json_array(COALESCE("
    "json_extract(m.data,'$.card'), json_extract(m.data,'$.task_id'), json_extract(m.data,'$.task'), substr(json_extract(m.data,'$.alert'), 11))) END)"
)


def _per_card(addressee: str, source: str = "", only: str = "1") -> str:
    """One row per card that message `m` names and the hub has: does the ask stand for it. `m` is the outer query's row, or `source`'s."""
    return (
        "SELECT x.message, t.message_id AS card, t.state, COALESCE(g.status,'') AS team, (COALESCE(g.status,'')!='archived' AND CASE x.kind"
        f" {_STANDS} ELSE 1 END) AS stands FROM (SELECT m.id AS message, i.value AS card, {_KIND} AS kind, {addressee} AS addressee,"
        " json_extract(m.data,'$.assignee') AS assignee, substr(json_extract(m.data,'$.tip'), 1, 12) AS tip"
        f" FROM {source}{_CARDS} i WHERE {only}) x JOIN tasks t ON t.message_id=x.card LEFT JOIN teams g ON g.id=t.team_id"
    )


# whom a direct message is for: the other member of its room
_PEER = "(SELECT om.agent_id FROM members om WHERE om.room_id=m.room_id AND om.agent_id != m.sender_id LIMIT 1)"
OUT_OF_DATE = (  # SQL over `messages m`: false for every message that is no reminder
    f"({_KIND} IN ({_KINDS}) AND COALESCE((SELECT MAX(p.stands)=0 FROM ({_per_card(_PEER)}) p), 0))"
)
# for a ring that waited (held, collected, retried): a new card that was finished or canceled meanwhile is nothing to be woken for either.
# In an inbox it stays: it is the card itself, not a reminder of it
NOTHING_LEFT = (
    f"({OUT_OF_DATE} OR (m.kind='task' AND EXISTS (SELECT 1 FROM tasks ft WHERE ft.message_id=m.id"
    " AND ft.state IN ('completed','failed','canceled'))))"
)


async def stands(c: Any, to: str, data: dict[str, Any]) -> bool:
    """Inside the transaction that is about to store a reminder with this `data` for `to`: is there still something to ask?"""
    async with c.execute(
        f"WITH m AS (SELECT '' AS id, 'system' AS kind, :data AS data) SELECT COALESCE((SELECT MAX(p.stands) FROM ({_per_card(':to')}) p), 1) AS s FROM m",  # noqa: S608 (fixed text)
        {"data": json.dumps(data), "to": to},
    ) as cur:
        row = await cur.fetchone()
    return bool(row["s"])


async def all_out_of_date(db: Database, seqs: list[int]) -> bool:
    """Does none of these messages ask for anything any more? (False for an empty list, and while one of them is anything else.)"""
    if not seqs:
        return False
    row = await db.fetchone(
        f"SELECT COUNT(*) AS n, COALESCE(SUM({NOTHING_LEFT}), 0) AS old FROM messages m WHERE m.seq IN (SELECT value FROM json_each(?))",  # noqa: S608
        (json.dumps(seqs),),
    )
    return row is not None and 0 < row["n"] == row["old"]


_NOW = {"completed": "is complete", "canceled": "was canceled", "failed": "has failed"}


def _why(card: str, state: str, team: str) -> str:
    if state in _NOW:
        return f"card {card} {_NOW[state]}"
    return f"card {card} {'is of an archived team' if team == 'archived' else 'does not wait for this now'}"


async def mark(db: Database, envs: list[dict[str, Any]]) -> None:
    """The read paths' share (messages.reactions.attach): the hub's own first line on every message whose ask is over, or is over for
    some of the cards it lists. In place; what was sent stays below it."""
    texts = {e["id"]: e for e in envs if e.get("kind") not in ("task", "task_update") and isinstance(e.get("content"), str)}  # fmt: skip
    if not texts:
        return
    only = f"m.id IN (SELECT value FROM json_each(?)) AND {_KIND} IN ({_KINDS})"
    over: dict[str, list[Any]] = {}
    standing: set[str] = set()
    for r in await db.fetchall(_per_card(_PEER, "messages m, ", only), (json.dumps(list(texts)),)):
        if r["stands"]:
            standing.add(r["message"])
        else:
            over.setdefault(r["message"], []).append(r)
    for mid, cards in over.items():
        named = "; ".join(_why(r["card"], r["state"], r["team"]) for r in cards[:NAMED])
        more = f"; and {len(cards) - NAMED} more" if len(cards) > NAMED else ""
        line = (
            f"[hub: partly out of date: {named}{more}]"
            if mid in standing
            else f"[hub: out of date, nothing to do here: {named}{more}]"
        )
        texts[mid]["content"] = f"{line}\n{texts[mid]['content']}"
