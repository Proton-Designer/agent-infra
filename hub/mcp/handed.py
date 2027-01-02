"""What one connection was given whole in the last 15 minutes: get_history shows such a message by its first line only, because chats
ask for the same page again and again. Ids, times and a fingerprint, in this process's memory: no text, and after a restart every
message is simply shown whole again.

The endpoint keeps no session (hub/mcp/hub.py is stateless), so "one connection" = the same token and the same agent. Nothing is
remembered for a connector that several chats speak through without a name: what one of them was given, another never saw. `whoami`
and `briefing` forget: they are what an agent calls when it starts, or starts again without what it had read."""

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


def _key(ctx: Any) -> Key:
    return request_of(ctx).scope["hub_auth"].token_id, agent_of(ctx).agent_id


def _print(env: dict[str, Any]) -> str:
    """Changes with what the message says: one that was changed is shown whole again."""
    said = json.dumps([env.get("content"), env.get("data")], sort_keys=True, default=str)
    return hashlib.sha256(said.encode()).hexdigest()[:16]


def forget(ctx: Any) -> None:
    _given.pop(_key(ctx), None)


def gave(ctx: Any, whole: list[dict[str, Any]]) -> None:
    """`whole`: what it was just given in full. Not one with a file: its text may not have come along."""
    whole = [env for env in whole if not env.get("attachments")]
    if not whole:
        return
    mine = _given.setdefault(_key(ctx), OrderedDict())
    _given.move_to_end(_key(ctx))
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
    mine, now = _given.get(_key(ctx)), clock()
    if not mine:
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
