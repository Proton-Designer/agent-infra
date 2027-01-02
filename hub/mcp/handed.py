"""What one connection was given whole in the last 15 minutes: get_history shows such a message by its header only (no text), because
chats ask for the same page again and again. Ids, times and a fingerprint, in this process's memory: no text, and after a restart every
message is simply shown whole again.

The endpoint keeps no session (hub/mcp/hub.py is stateless), so "one connection" = the same token and the same agent. Nothing is
remembered for a connector that several chats speak through without a name: what one of them was given, another never saw.

A reader can lose what it read and the hub does not see it: a chat is compacted, a subagent reads with its parent's token, an answer
never arrives. So a message is left out ONCE: after that it is whole again, and whoever asks a second time has it. Where the hub does
see a new start it forgets at once: `whoami`, `briefing`, and the two briefs that the hooks of a Claude Code agent fetch at a start,
/clear, compaction and resume (`GET /v1/agents/me/pipeline-brief`, `/handoff-brief`)."""

from __future__ import annotations

import hashlib
import json
import time
from collections import OrderedDict
from typing import Any

from hub.agents import personas_requests
from hub.mcp.auth import agent_of, app_of, request_of

FOR_S = 15 * 60
MAX_IDS = 400  # per connection: the newest
MAX_CONNECTIONS = 1000

Key = tuple[str, str]
_given: OrderedDict[Key, OrderedDict[str, tuple[float, str]]] = OrderedDict()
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
    for key in [k for k in _given if k[1] == agent_id]:
        del _given[key]


def left_out(ctx: Any, ids: list[str]) -> None:
    """Shown by their header now: the next time they are whole."""
    if not (key := _key(ctx)):
        return
    mine = _given.get(key, {})
    for id in ids:
        mine.pop(id, None)


def gave(ctx: Any, whole: list[dict[str, Any]]) -> None:
    """`whole`: what it was just given in full. Not one with a file: its text may not have come along."""
    whole = [env for env in whole if not env.get("attachments")]
    if not whole or not (key := _key(ctx)):
        return
    mine = _given.setdefault(key, OrderedDict())
    _given.move_to_end(key)
    now = clock()
    for env in whole:
        mine.pop(env["id"], None)
        mine[env["id"]] = (now, _print(env))
    while len(mine) > MAX_IDS:
        mine.popitem(last=False)
    while len(_given) > MAX_CONNECTIONS:
        _given.popitem(last=False)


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
