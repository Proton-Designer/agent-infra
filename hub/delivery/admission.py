"""Admission control (TASK-230, Comms v2 §4.5), HUB_ADMISSION=1; off = everything is delivered whole, as before. No model: fixed rules.

FULL  Ayman's own words, an @mention, a message whose data.to is me, a DM, a thread I started, replied in or am assigned, a reply to a message of mine.
LITE  anything else in a room I follow (members.notify='all'): header only, the body replaced by how to fetch it (unless body and
      data are so small that the replacement would cost more).
MUTE  the rest: rooms I joined but do not follow, hub events. Not delivered or pushed; read_inbox(all=true) and get_history show it.

Nothing from Ayman and nothing addressed to me can be muted or cut: those are the first test in both predicates."""

from __future__ import annotations

import json
import os
from typing import Any

from hub.db.conn import Database
from hub.delivery.addressed import cc_sql, mention_sql, thread_sql
from hub.mcp.core_tools import opens
from hub.messages.reserved import directive_sql

ON = os.environ.get("HUB_ADMISSION", "") in ("1", "true", "on")
OWNER = "ayman"
KEEP_WHOLE = 160  # body + data bytes: this little costs less than the header and the get_message that would replace it

# SQL over `m` (messages), `r` (rooms) and `mem` (my membership); :me is the reader. Fixed text only.
FULL_SQL = (
    "(m.sender_id='ayman' OR r.kind='dm'"
    f" OR {mention_sql(':me')}"
    " OR json_extract(m.data,'$.to')=:me"
    f" OR {directive_sql()}"  # from the hub's delivery table, never from data
    # a new task's caused_by is its lineage (service._lineage: the loop breaker's bookkeeping), not a reply to anyone
    " OR EXISTS (SELECT 1 FROM messages p WHERE p.sender_id=:me AND p.id=m.caused_by AND m.kind NOT IN ('task','handoff'))"
    f" OR {thread_sql(':me')})"  # THREAD-RING: a thread I started, replied in or am assigned: the one definition
)
# TASK-243: a ledger's decision message also reaches its task's assignee (header only, unless it is theirs for another reason)
LEDGER_SQL = (
    "EXISTS (SELECT 1 FROM task_ledger l JOIN tasks lt ON lt.message_id=l.task_id"
    " WHERE l.message_id=m.id AND lt.assignee_id=:me)"
)
ADMIT_SQL = f"({FULL_SQL} OR {LEDGER_SQL} OR {cc_sql(':me')} OR (mem.notify='all' AND m.kind!='system' AND m.sender_id!='system'))"


def active(agent_id: str) -> bool:
    return ON and agent_id != OWNER  # his own views are never filtered


def header_only(env: dict[str, Any]) -> dict[str, Any]:
    body = env.get("content") or ""
    size = len(body.encode())
    data = env.get("data")
    if (
        size
        + (0 if data is None else len(json.dumps(data, ensure_ascii=False, default=str).encode()))
        <= KEEP_WHOLE
    ):
        return env
    return {
        **env,
        "content": f'[{size} bytes not sent: get_message("{env["id"]}") or {opens("id", env["id"], env.get("room"))}]',
        "data": None,
        "lite": True,
        "body_bytes": size,
    }


async def project(
    db: Database, agent_id: str, envs: list[dict[str, Any]], *, force: bool = False
) -> list[dict[str, Any]]:
    """What was admitted, each whole or header only."""
    if not envs or not (force or active(agent_id)):  # force: TASK-237, near the usage limit
        return envs
    marks = ",".join(f":s{i}" for i in range(len(envs)))  # placeholders only
    params: dict[str, Any] = {"me": agent_id} | {f"s{i}": e["seq"] for i, e in enumerate(envs)}
    rows = await db.fetchall(
        f"SELECT m.seq FROM messages m JOIN rooms r ON r.id=m.room_id WHERE m.seq IN ({marks}) AND {FULL_SQL}",  # noqa: S608
        params,
    )
    full = {row["seq"] for row in rows}
    return [
        e if e["seq"] in full or e.get("trust") == "owner_verified" else header_only(e)
        for e in envs
    ]
