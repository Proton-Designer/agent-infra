"""THREAD-RING: "this message is for me", defined ONCE. Everything that decides whether a message rings, pushes, counts or queues
for an agent reads these pieces, so the wake dispatcher, the doorbell, the ladder, the unread counts the hooks print ("hub: N for
you"), the briefing and the inbox can never disagree again.

  for me = a DM  OR  an @mention  OR  a reply in a thread I am part of  (OR the room is one I hear everything in: members.notify='all',
  which is a property of the membership, so callers add it next to this where they have `mem`)

A thread I am part of = one whose root I sent, one I replied in, or one whose root is a task assigned to me. A message is never for
its own sender (callers exclude the sender first, and the clauses below also leave it out: I never reply to myself into a ring).

ROOM-ADDRESSING: a reader the sender put in `cc` is never rung by that message (a mention of them wins: the send drops it from
cc). With hub_state `room_addressing_mode` = on, hearing everything in a group room no longer rings (members.notify is not
rewritten, so switching off restores it); Ayman is a person and keeps hearing his rooms. `shadow` (the default) rings as before and
the wake dispatcher records what `on` would have skipped.

All SQL is fixed text over `m` (messages) and `r` (rooms); `me` is a SQL expression for the reader (`:me`, `mem.agent_id`)."""

from __future__ import annotations

from typing import Any

from hub.db.conn import Database

ADDRESSING_KEY = "room_addressing_mode"
MODES = ("off", "shadow", "on")
_ON_SQL = f"EXISTS (SELECT 1 FROM hub_state hs WHERE hs.key='{ADDRESSING_KEY}' AND hs.value='on')"


async def addressing_mode(db: Database) -> str:
    row: Any = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (ADDRESSING_KEY,))
    return row["value"] if row and row["value"] in MODES else "shadow"


def cc_sql(me: str = ":me") -> str:
    return f"EXISTS (SELECT 1 FROM json_each(COALESCE(m.cc, '[]')) c WHERE c.value={me})"


def hears_all_sql(me: str = ":me") -> str:
    """`me` is rung by this message only because of members.notify='all'. Over `m`, `r` and `mem` (me's membership)."""
    return (
        f"(mem.notify='all' AND NOT {cc_sql(me)}"
        f" AND (r.kind='dm' OR {me}='ayman' OR NOT {_ON_SQL}))"
    )


def thread_sql(me: str = ":me") -> str:
    """A REPLY (m.thread_root set) in a thread `me` sent the root of, replied in, or is the assignee of the root's task."""
    return (
        f"(m.thread_root IS NOT NULL AND m.sender_id != {me} AND NOT {cc_sql(me)} AND ("
        f"EXISTS (SELECT 1 FROM messages tr WHERE tr.id=m.thread_root AND tr.sender_id={me})"  # I sent the root
        f" OR EXISTS (SELECT 1 FROM messages mine WHERE mine.thread_root=m.thread_root AND mine.sender_id={me})"  # I replied in it
        f" OR EXISTS (SELECT 1 FROM tasks t WHERE t.message_id=m.thread_root AND t.assignee_id={me})))"  # my task
    )


def mention_sql(me: str = ":me") -> str:
    return f"EXISTS (SELECT 1 FROM json_each(COALESCE(m.mentions, '[]')) j WHERE j.value={me})"


def addressed_sql(me: str = ":me") -> str:
    """A DM, an @mention, or a reply in a thread I am part of. Over `m` and `r` (the message's room)."""
    return f"(r.kind='dm' OR {mention_sql(me)} OR {thread_sql(me)})"


async def thread_reply_in(c: Any, seq: int, agent_id: str) -> bool:
    """`thread_sql` for one message and one agent inside an open write transaction (the quota hold runs in the sender's)."""
    async with c.execute(
        f"SELECT 1 FROM messages m WHERE m.seq=:seq AND {thread_sql(':me')}",  # noqa: S608 (fixed text)
        {"seq": seq, "me": agent_id},
    ) as cur:
        return await cur.fetchone() is not None


async def thread_reply_for(db: Database, seq: int, agent_id: str) -> bool:
    """The same `thread_sql`, for one message and one agent (the wake dispatcher decides per member)."""
    row: Any = await db.fetchone(
        f"SELECT 1 FROM messages m WHERE m.seq=:seq AND {thread_sql(':me')}",  # noqa: S608 (fixed text)
        {"seq": seq, "me": agent_id},
    )
    return row is not None
