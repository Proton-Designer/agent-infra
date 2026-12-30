"""PAIR-LIMIT-PROGRESS: the loop limits stop loops, not work. What a chain is over, and what counts as progress.

A chain of exactly two agents is over the pair limit when more than PAIR_LIMIT of its messages are BOTH inside PAIR_WINDOW_S and
newer than their last progress, or when it reaches PAIR_CEILING in 24 h whatever they did. What happens then is
hub/messages/breaks.py. A person's post starts the counts again.

Progress is a record the hub made itself, never words in a message: a commit reported, a review verdict, a card's arrival at
review or complete, a deploy. Each counts the first time only (per sha, per card and verdict's sha, per card and stage), by one
of those in the chain, on a card of a team one of them is in (a commit on main: by one of them). So moving a card to and fro,
repeating a verdict or amending a card's commit buys nothing. A commit on main counts by its sha alone (no patch id is reported
for it), so an amended one counts again; the ceiling bounds that."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from hub.limits import manager as limits_cfg

DAY_S = 86400


@dataclass(frozen=True)
class Paused:
    messages: int  # how many are in the chain already, in the span that paused it
    ceiling: bool  # the 24 h ceiling, not the quick back and forth


def _ago(now_ts: str, seconds: int) -> str:
    then = datetime.fromisoformat(now_ts.replace("Z", "+00:00")) - timedelta(seconds=seconds)
    return then.isoformat(timespec="milliseconds").replace("+00:00", "Z")


# the teams of those in the chain
_TEAMS = "(SELECT team_id FROM team_members WHERE agent_id IN (SELECT value FROM json_each(:who)) AND removed_at IS NULL)"
# a card's arrival at a stage, by either way a card is moved
_STAGE = "('task.stage','task.update')"

_LAST = f"""
SELECT MAX(at) AS at FROM (
  SELECT c.at FROM card_commits c JOIN tasks t ON t.message_id = c.task_id
   WHERE c.at > :since AND t.assignee_id IN (SELECT value FROM json_each(:who)) AND t.team_id IN {_TEAMS}
     AND (c.patch_id = '' OR NOT EXISTS (SELECT 1 FROM card_commits o WHERE o.patch_id = c.patch_id AND o.at < c.at))
  UNION ALL
  SELECT at FROM commit_agents WHERE at > :since AND agent_id IN (SELECT value FROM json_each(:who))
  UNION ALL
  SELECT l.at FROM audit_log l JOIN tasks t ON t.message_id = l.target
   WHERE l.at > :since AND l.action = 'task.review.verdict' AND l.agent_id IN (SELECT value FROM json_each(:who)) AND t.team_id IN {_TEAMS}
     AND NOT EXISTS (SELECT 1 FROM audit_log o WHERE o.target = l.target AND o.action = l.action AND o.id < l.id
                     AND json_extract(o.detail, '$.sha') IS json_extract(l.detail, '$.sha'))
  UNION ALL
  SELECT l.at FROM audit_log l JOIN tasks t ON t.message_id = l.target
   WHERE l.at > :since AND l.action IN {_STAGE} AND t.team_id IN {_TEAMS}
     AND json_extract(l.detail, '$.to') IN ('review','completed')
     AND (l.agent_id IN (SELECT value FROM json_each(:who))
          OR (json_extract(l.detail, '$.by') = 'git' AND t.assignee_id IN (SELECT value FROM json_each(:who))))  -- the hub saw the commit or the deploy
     AND NOT EXISTS (SELECT 1 FROM audit_log o WHERE o.target = l.target AND o.action IN {_STAGE} AND o.id < l.id
                     AND json_extract(o.detail, '$.to') = json_extract(l.detail, '$.to'))
)
"""  # noqa: S608 (fixed text)


async def last(conn: Any, who: list[str], since: str) -> str | None:
    """When those in `who` last finished something, if after `since`. THE one answer to "is this going anywhere": a judge that
    reads the work would plug in here."""
    async with conn.execute(_LAST, {"who": json.dumps(who), "since": since}) as cur:
        row = await cur.fetchone()
    return row["at"]


async def paused(
    conn: Any, room_id: str, chain: str, sender_id: str, now_ts: str, spoke: int
) -> Paused | None:
    """Would one more message from `sender_id` be one too many? `spoke`: seq of the last message of a person in the room.
    Asked inside the write that stores the message, so two sends at once cannot both pass."""
    if not limits_cfg.PAIR_LIMIT:
        return None
    async with conn.execute(
        # +room_id: the chain's own index, not a walk over every message of the room
        "SELECT sender_id, created_at FROM messages WHERE (chain_id=? OR id=?) AND +room_id=? AND +seq > ?"
        " AND card_event=0 AND NOT (kind='task' AND caused_by IS NOT NULL)",
        (chain, chain, room_id, spoke),
    ) as cur:
        rows = await cur.fetchall()
    who = {r["sender_id"] for r in rows} | {sender_id}
    if len(who) != 2:
        return None
    day_ago = _ago(now_ts, DAY_S)
    if (today := sum(r["created_at"] > day_ago for r in rows)) >= limits_cfg.PAIR_CEILING:
        return Paused(today, ceiling=True)
    since = _ago(now_ts, limits_cfg.PAIR_WINDOW_S)
    if (recent := sum(r["created_at"] > since for r in rows)) < limits_cfg.PAIR_LIMIT:
        return None  # the usual case: progress is not even looked up
    if moved := await last(conn, sorted(who), since):
        recent = sum(r["created_at"] > moved for r in rows)
    return Paused(recent, ceiling=False) if recent >= limits_cfg.PAIR_LIMIT else None
