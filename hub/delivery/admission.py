"""Admission control (TASK-230, Comms v2 §4.5), HUB_ADMISSION=1; off = everything is delivered whole, as before. No model: fixed rules.

FULL  Ayman's own words, an @mention, a message whose data.to is me, a DM, a thread I started, replied in or am assigned, a reply to a message of mine.
LITE  anything else in a room I follow (members.notify='all'): header only, the body replaced by how it starts and how to fetch it
      (unless body and data are so small that the replacement would cost more).
ONCE  a card update whose text the hub also sent me as a direct message (`told`, set by the hub): one line that says so. The direct
      message is whole, and the update stays as it is for the card and for everybody else.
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
STARTS = 60  # characters of a shortened message that are shown: as many as the compact format shows (compact.GIST_MAX)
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


def _start(body: str) -> str:
    """How a message begins, on one line: enough to see whether the rest is worth a call."""
    words = " ".join(body[: 4 * STARTS].split())
    return words if len(words) <= STARTS else words[:STARTS].rstrip() + "…"


def told_directly(env: dict[str, Any], agent_id: str) -> bool:
    data = env.get("data")
    return (
        env.get("kind") == "task_update" and isinstance(data, dict) and data.get("told") == agent_id
    )


def header_only(env: dict[str, Any], once: bool = False) -> dict[str, Any]:
    body = env.get("content") or ""
    size = len(body.encode())
    data = env.get("data")
    if once:  # the id too: the direct message can have been held back
        said = f"[{_start(body)} The whole text is in your direct message from its sender, or {opens('id', env['id'], env.get('room'))}]"
    else:
        said = f'[{size} bytes not sent: get_message("{env["id"]}") or {opens("id", env["id"], env.get("room"))}]'
    if size + (
        0 if data is None else len(json.dumps(data, ensure_ascii=False, default=str).encode())
    ) <= max(KEEP_WHOLE, len(said.encode())):
        return env
    return {
        **env,
        "content": said,
        "data": None,
        "lite": True,
        # how it starts; the compact format shows only this, as it does for every message it shortens (its legend says how to open one)
        **({} if once else {"start": _start(body)}),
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
    out = []
    for e in envs:
        if e.get("trust") == "owner_verified":
            out.append(e)
        elif told_directly(e, agent_id):
            out.append(header_only(e, once=True))
        else:
            out.append(e if e["seq"] in full else header_only(e))
    return out
