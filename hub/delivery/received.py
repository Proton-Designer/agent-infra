"""RECEIVED: "has this agent got this message", answered ONCE, from what the hub already stores (no table of its own, no copy).

  read      its read cursor passed the message, or a wait_for_message without `room` handed it over (`wait_seq`: such a wait
            returns what is addressed to the reader in order, so its cursor is exact for that and says nothing about room chatter)
  received  read, OR its session displayed it, OR it acknowledged it, said working_on, reacted to it, OR answered: a later post of
            its own in that DM or in that thread (a post elsewhere in a busy room says nothing)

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
from hub.delivery import addressed


def read_sql(me: str = ":me") -> str:
    return (
        "(m.seq <= mem.last_read_seq OR (m.seq <= mem.wait_seq"
        f" AND NOT {addressed.cc_sql(me)} AND (m.sender_id='ayman'"
        f" OR EXISTS (SELECT 1 FROM rooms r WHERE r.id=m.room_id AND {addressed.addressed_sql(me)}))))"
    )


def received_sql(me: str = ":me") -> str:
    return (
        f"({read_sql(me)}"
        f" OR EXISTS (SELECT 1 FROM hub_state hs, json_each(hs.value) j WHERE hs.key='displayed:' || {me} AND j.value=m.id)"
        f" OR EXISTS (SELECT 1 FROM acks k WHERE k.message_id=m.id AND k.agent_id={me})"
        f" OR EXISTS (SELECT 1 FROM message_reactions mr WHERE mr.message_id=m.id AND mr.agent_id={me})"
        f" OR EXISTS (SELECT 1 FROM receipt_events e WHERE e.room_id=m.room_id AND e.agent_id={me} AND e.kind='working' AND e.seq=m.seq)"
        f" OR EXISTS (SELECT 1 FROM rooms xr JOIN messages x ON x.room_id=xr.id AND x.seq > m.seq AND x.sender_id={me}"
        " WHERE xr.id=m.room_id AND xr.kind='dm')"
        f" OR EXISTS (SELECT 1 FROM messages x WHERE x.thread_root IN (m.id, m.thread_root) AND x.seq > m.seq AND x.sender_id={me}))"
    )


async def still_open(
    db: Database, agent_id: str, seqs: Iterable[int], *, outsider: bool = False
) -> list[Any]:
    """Those of the messages `seqs` that `agent_id` has not received: seq, room (rid, rname) and whether it is addressed to it
    (direct). What it can no longer see (deleted, or it left the room) is not open. `outsider`: a message from a room it is not in
    counts as open (Ayman is rung for #ops lines without being a member, and the hub cannot know that he saw one)."""
    return await db.fetchall(
        f"SELECT m.seq, r.id AS rid, r.name AS rname, {addressed.addressed_sql(':me')} AS direct"
        " FROM json_each(:seqs) s JOIN messages m ON m.seq=s.value JOIN rooms r ON r.id=m.room_id"
        " LEFT JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:me"
        f" WHERE CASE WHEN mem.agent_id IS NULL THEN :outsider ELSE NOT {received_sql()} END ORDER BY m.seq",
        {"me": agent_id, "seqs": json.dumps(sorted(set(seqs))), "outsider": int(outsider)},
    )
