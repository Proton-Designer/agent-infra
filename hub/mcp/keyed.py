"""CHAT-KEYS: the one place a tool call can become a keyed child (hub/agents/chat_keys.py).

The reduced (connector) tool set is registered through `keyed`, which adds the optional `agent_key` argument (advertised only
with the flag on, accepted either way, so a chat still passing a key never speaks as the door unnoticed). The key is taken
out of the arguments here, before the tool, its audit row or anything else sees them."""

from __future__ import annotations

import functools
import inspect
from collections.abc import Awaitable, Callable
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import Field

from hub.agents import chat_keys
from hub.db.audit import audit
from hub.limits import get_limits
from hub.mcp.auth import agent_of, app_of
from hub.rooms.errors import HubError

HELP = "If your Instructions give you an Agent Hub key, pass it here on every call: it makes the call yours, not the shared one."


def keyed(name: str, fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(fn)
    async def call(ctx: Context, *, agent_key: str | None = None, **kw: Any) -> Any:
        if not agent_key:
            return await fn(ctx, **kw)
        door, state = agent_of(ctx), app_of(ctx).state
        if not chat_keys.ON and not await chat_keys.any_made(state.db):
            return await fn(ctx, **kw)  # the feature was never used here: as before
        try:
            child = await chat_keys.resolve(state.db, door, agent_key.strip())
        except chat_keys.ChatKeyError as e:
            try:  # guessing costs the door's budget like any call
                await get_limits(state).check_tool(state.db, door)
            except HubError as limited:
                raise ToolError(f"429: {limited.detail}") from None
            async with state.db.write() as c:
                await audit(c, door.agent_id, f"mcp.{name}", None, {"error": e.code}, ok=False)
            raise ToolError(f"{e.status}: {e.message}") from None
        await chat_keys.touch(state.db, child.agent_id)
        if presence := getattr(state, "presence", None):
            await presence.heartbeat(child.agent_id)
        token = chat_keys.acting.set(child)
        try:
            return await fn(ctx, **kw)
        finally:
            chat_keys.acting.reset(token)

    # the SDK builds the input schema from the signature: the tool's own (evaluated where it was written) plus the key
    sig = inspect.signature(fn, eval_str=True)
    extra = inspect.Parameter(
        chat_keys.PARAM,
        inspect.Parameter.KEYWORD_ONLY,
        default=None,
        annotation=Annotated[str | None, Field(max_length=100, description=HELP)],
    )
    params = [*sig.parameters.values(), extra]
    call.__signature__ = sig.replace(parameters=params)  # type: ignore[attr-defined]
    call.__annotations__ = {p.name: p.annotation for p in params} | {
        "return": sig.return_annotation
    }
    return call
