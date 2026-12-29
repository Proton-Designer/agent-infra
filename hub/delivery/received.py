"""RECEIVED: "has this agent got this message", answered ONCE, from what the hub already stores (no table of its own, no copy).

  read      its read cursor passed the message, or a read that leaves something out returned it (wait_for_message without `room`,
            mentions_only: inbox.mark_handed). `wait_seq`: such a read returns what is for the reader in order, so that cursor is
            exact for this and says nothing about the rest
  received  read, OR its session displayed it, OR it acknowledged it, said working_on, reacted to it, OR answered: a later post of
            its own in that DM or in that thread (a post elsewhere in a busy room says nothing). A post it was already writing when
            the message came is no answer: one sent with the MCP `send` soon after it counts only if the agent looked at the hub
            in between (the audit log has every tool call), unless it replies to that very message.

A sign of life (a heartbeat, any other call) is NEVER one of them: it proves that the agent runs, not that it read its mail.

The unread alarm, held and repeated rings, `wake_unread`, the doorbell's retries, the ladder, the load of a role holder and the queue
position use `received_sql`. The inbox and the counts a session is nudged with use `read_sql`: a message that was only displayed stays
in the inbox, because a new session of the same agent still has to learn of it. tests/delivery/test_received.py fails when another
module of the hub's delivery compares a cursor by itself.

Fixed SQL text over `m` (messages) and `mem` (the reader's membership); `me` is a SQL expression for the reader."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from hub.db.conn import Database
from hub.delivery import addressed, notices, reminders

SHOWN = (
    "displayed"  # hub_state `displayed:<agent>`: what its session showed (inbox.record_displayed)
)
HANDED = "handed"  # hub_state `handed:<agent>`: messages a partial read returned while an older one it left out holds the cursor back


def _listed(key: str, me: str) -> str:
    return f"EXISTS (SELECT 1 FROM hub_state hs, json_each(hs.value) j WHERE hs.key='{key}:' || {me} AND j.value=m.id)"


def for_me_sql(me: str = ":me", now: bool = True) -> str:
    """What "N for you" counts, whoever counts it: a DM, an @mention, a reply in my thread, or Ayman's own words; never a copy for my
    information, never a task_update that rings nobody. What is said in a room I hear everything in reaches me (hears_all_sql) and
    is not for me. `now`: as notices.rings_sql."""
    return f"((m.sender_id='ayman' OR {addressed.addressed_sql(me)}) AND NOT {addressed.cc_sql(me)} AND {notices.rings_sql(me, now)})"


def read_sql(me: str = ":me") -> str:
    return (
        f"(m.seq <= mem.last_read_seq OR {_listed(HANDED, me)}"
        f" OR (m.seq <= mem.wait_seq AND EXISTS (SELECT 1 FROM rooms r WHERE r.id=m.room_id AND {for_me_sql(me, now=False)})))"
    )


def _at(ts: str, later: str) -> str:
    return f"strftime('%Y-%m-%dT%H:%M:%fZ', {ts}, '{later}')"


_LOOKED = (
    "('mcp.read_inbox','mcp.wait_for_message','mcp.get_history','mcp.get_message','mcp.briefing')"
)


def _knew_sql(me: str) -> str:
    """`me` can have known `m` when it posted `x`. Only a post within ten minutes is doubted: whatever ring waited is out by then.
    A look that was refused showed it nothing. Both looks at the audit log are bounded by time, its one index."""
    return (
        f"(x.created_at >= {_at('m.created_at', '+10 minutes')}"
        f" OR NOT EXISTS (SELECT 1 FROM audit_log a WHERE a.at >= x.created_at AND a.at <= {_at('x.created_at', '+30 seconds')}"
        f" AND a.agent_id={me} AND a.action='mcp.send')"
        " OR EXISTS (SELECT 1 FROM audit_log a WHERE a.at >= m.created_at AND a.at <= x.created_at"
        f" AND a.agent_id={me} AND a.action IN {_LOOKED} AND COALESCE(json_extract(a.detail,'$.ok'),1)))"
    )


def displayed_sql(me: str = ":me") -> str:
    return _listed(SHOWN, me)


def acted_sql(me: str = ":me") -> str:
    """It did something with the message: acknowledged, reacted, said working_on or answered."""
    return (
        f"(EXISTS (SELECT 1 FROM acks k WHERE k.message_id=m.id AND k.agent_id={me})"
        f" OR EXISTS (SELECT 1 FROM message_reactions mr WHERE mr.message_id=m.id AND mr.agent_id={me})"
        f" OR EXISTS (SELECT 1 FROM receipt_events e WHERE e.room_id=m.room_id AND e.agent_id={me} AND e.kind='working' AND e.seq=m.seq)"
        f" OR EXISTS (SELECT 1 FROM rooms xr JOIN messages x ON x.room_id=xr.id AND x.seq > m.seq AND x.sender_id={me}"
        f" WHERE xr.id=m.room_id AND xr.kind='dm' AND (x.thread_root=m.id OR {_knew_sql(me)}))"
        " OR EXISTS (SELECT 1 FROM messages x WHERE x.thread_root IN (m.id, m.thread_root) AND x.seq > m.seq"
        f" AND x.sender_id={me} AND (x.thread_root=m.id OR {_knew_sql(me)})))"
    )


def received_sql(me: str = ":me") -> str:
    return f"({read_sql(me)} OR {displayed_sql(me)} OR {acted_sql(me)})"


async def still_open(
    db: Database, agent_id: str, seqs: Iterable[int], *, outsider: bool = False
) -> list[Any]:
    """Those of the messages `seqs` that `agent_id` has not received and that still ask for something (a card one is about may be
    finished meanwhile: hub/delivery/reminders.py), so what a ring that waited is still for: seq, room (rid, rname) and whether it is addressed to it
    (direct). What it can no longer see (deleted, or it left the room) is not open. `outsider`: a message from a room it is not in
    counts as open (Ayman is rung for #ops lines without being a member, and the hub cannot know that he saw one)."""
    return await db.fetchall(
        f"SELECT m.seq, r.id AS rid, r.name AS rname, {addressed.addressed_sql(':me')} AS direct"
        " FROM json_each(:seqs) s JOIN messages m ON m.seq=s.value JOIN rooms r ON r.id=m.room_id"
        " LEFT JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:me"
        f" WHERE CASE WHEN mem.agent_id IS NULL THEN :outsider ELSE NOT {received_sql()} END"
        f" AND NOT {reminders.NOTHING_LEFT} ORDER BY m.seq",
        {"me": agent_id, "seqs": json.dumps(sorted(set(seqs))), "outsider": int(outsider)},
    )
