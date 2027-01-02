"""What one connection was given whole in the last 15 minutes: get_history shows such a message by its header only (no text), because
chats ask for the same page again and again. Ids, times and a fingerprint, in this process's memory: no text, and after a restart every
message is simply shown whole again.

The endpoint keeps no session (hub/mcp/hub.py is stateless), so "one connection" = the same token and the same agent. Nothing is
remembered for a connector that several chats speak through without a name: what one of them was given, another never saw.

A reader can lose what it read and the hub does not see it: a chat is compacted, a subagent reads with its parent's token, an answer
never arrives. So a message is left out ONCE: after that it is whole again, and whoever asks a second time has it. Where the hub does
see a new start it forgets at once: `whoami`, `briefing`, and the two briefs that the hooks of a Claude Code agent fetch at a start,
/clear, compaction and resume (`GET /v1/agents/me/pipeline-brief`, `/handoff-brief`).

What leaving out saves, and whether it was wrong, is counted per day and agent in hub_state (`count`, `report`): numbers only.
`again` = left out, and given whole to the same connection within 5 minutes after all; `asked` = of those, asked for by id or with
whole=true, not merely the next page."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import OrderedDict
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents import personas_requests
from hub.db.conn import Database
from hub.db.util import now
from hub.mcp.auth import agent_of, app_of, request_of

FOR_S = 15 * 60
MAX_IDS = 400  # per connection: the newest
MAX_CONNECTIONS = 1000
AGAIN_S = 5 * 60  # whole again this soon after it was left out: leaving it out was probably wrong
KEPT = "history-once:"  # + the day (UTC): {agent: [left out, characters saved, again, of those asked for]}
KEEP_DAYS = 30
log = logging.getLogger(__name__)

Key = tuple[str, str]
_given: OrderedDict[Key, OrderedDict[str, tuple[float, str]]] = OrderedDict()
_left: OrderedDict[Key, OrderedDict[str, float]] = OrderedDict()  # id -> when it was left out
clock = time.monotonic


def _key(ctx: Any) -> Key | None:
    """The connection. None when HUB_HISTORY_ONCE is off: nothing is then remembered for it, so nothing is left out."""
    if not app_of(ctx).state.settings.history_once:
        return None
    return request_of(ctx).scope["hub_auth"].token_id, agent_of(ctx).agent_id


def _print(env: dict[str, Any]) -> str:
    """Changes with what the message says: one that was changed is shown whole again."""
    said = json.dumps([env.get("content"), env.get("data")], sort_keys=True, default=str)
    return hashlib.sha256(said.encode()).hexdigest()[:16]


def forget(agent_id: str) -> None:
    """It starts, or starts again: under each of its tokens, because a hook may hold another one than the tools."""
    for kept in (
        _given,
        _left,
    ):  # what it reads after a new start says nothing about what was left out before it
        for key in [k for k in kept if k[1] == agent_id]:
            del kept[key]


def _bounded(kept: OrderedDict[Key, OrderedDict[str, Any]], key: Key) -> None:
    kept.move_to_end(key)
    while len(kept[key]) > MAX_IDS:
        kept[key].popitem(last=False)
    while len(kept) > MAX_CONNECTIONS:
        kept.popitem(last=False)


def _chars(env: dict[str, Any]) -> int:
    said = (env.get("content"), env.get("data"))
    return sum(len(x if isinstance(x, str) else json.dumps(x, default=str)) for x in said if x)


def left_out(ctx: Any, envs: list[dict[str, Any]]) -> tuple[int, int]:
    """Shown by their header now: the next time they are whole. (How many, the characters of text not sent.)"""
    if not envs or not (key := _key(ctx)):
        return 0, 0
    mine, gone, at = _given.get(key, {}), _left.setdefault(key, OrderedDict()), clock()
    for env in envs:
        mine.pop(env["id"], None)
        gone[env["id"]] = at
    _bounded(_left, key)
    return len(envs), sum(map(_chars, envs))


def gave(ctx: Any, whole: list[dict[str, Any]]) -> int:
    """`whole`: what it was just given in full. Returns how many of them had been left out in the last 5 minutes. Not remembered: one
    with a file, as its text may not have come along."""
    if not whole or not (key := _key(ctx)):
        return 0
    now, gone = clock(), _left.get(key, {})
    again = sum(
        now - at < AGAIN_S for env in whole if (at := gone.pop(env["id"], None)) is not None
    )
    whole = [env for env in whole if not env.get("attachments")]
    if whole:
        mine = _given.setdefault(key, OrderedDict())
        for env in whole:
            mine.pop(env["id"], None)
            mine[env["id"]] = (now, _print(env))
        _bounded(_given, key)
    return again


async def count(ctx: Any, left: int = 0, chars: int = 0, again: int = 0, asked: int = 0) -> None:
    """Add to today's numbers of this agent. A count that cannot be written costs nobody their answer."""
    if not (left or again):
        return
    who, today = agent_of(ctx).agent_id, datetime.now(UTC).date().isoformat()
    oldest = (datetime.now(UTC) - timedelta(days=KEEP_DAYS)).date().isoformat()
    try:
        async with app_of(ctx).state.db.write() as c:
            async with c.execute("SELECT value FROM hub_state WHERE key=?", (KEPT + today,)) as cur:
                row = await cur.fetchone()
            day = json.loads(row[0]) if row else {}
            day[who] = [a + b for a, b in zip(day.get(who, [0] * 4), (left, chars, again, asked), strict=True)]  # fmt: skip
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (KEPT + today, json.dumps(day), now()),
            )
            await c.execute("DELETE FROM hub_state WHERE key GLOB ? AND key < ?", (KEPT + "*", KEPT + oldest))  # fmt: skip
    except Exception:
        log.exception("history-once: today's numbers were not written")


async def report(db: Database, days: int = 7) -> list[dict[str, Any]]:
    """The last `days` days, newest first, one line per day and agent."""
    first = (datetime.now(UTC) - timedelta(days=days - 1)).date().isoformat()
    rows = await db.fetchall(
        "SELECT key, value FROM hub_state WHERE key GLOB ? AND key >= ? ORDER BY key DESC",
        (KEPT + "*", KEPT + first),
    )
    names = ("left_out", "chars_saved", "again", "asked")
    return [
        {"day": r["key"].removeprefix(KEPT), "agent": agent, **dict(zip(names, n, strict=True))}
        for r in rows
        for agent, n in sorted(json.loads(r["value"]).items())
    ]


async def before(ctx: Any, shown: list[dict[str, Any]]) -> dict[str, int]:
    """id -> how many minutes ago, of those among `shown` that this connection has. Never one of Ayman's own."""
    key, now = _key(ctx), clock()
    if not key or not (mine := _given.get(key)):
        return {}
    out = {
        env["id"]: int((now - got[0]) // 60)
        for env in shown
        if env.get("trust") != "owner_verified"
        and (got := mine.get(env["id"]))
        and now - got[0] < FOR_S
        and got[1] == _print(env)
    }
    who = agent_of(ctx)
    if out and await personas_requests.shared(app_of(ctx).state.db, who):
        return {}
    return out
