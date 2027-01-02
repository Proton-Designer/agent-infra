"""One audit row for a tool call that is refused before a tool runs: wrong arguments, a tool this caller does not have, a request over
the size limit. Without it the audit log cannot tell "it never tried" from "it tried and was turned away".

The row holds the tool, which arguments were wrong and how, and the size limit: never a value. At most ROWS_PER_MIN rows a minute per
agent; the next row says how many were left out."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp_types import TextContent
from pydantic import ValidationError

from hub.agents import personas
from hub.auth.deps import AuthContext
from hub.db.audit import audit
from hub.limits.ratelimit import RateLimiter
from hub.mcp import tool_lists
from hub.mcp.auth import app_of, request_of
from hub.teams import cloud_members

log = logging.getLogger("hub.mcp")
ROWS_PER_MIN = 10
_WORD = re.compile(r"[a-z][a-z0-9_]{0,39}")
_NAME = re.compile(rb'"name"\s*:\s*"([a-z][a-z0-9_]{0,39})"')


def _why(e: ValidationError) -> str:
    """`attachment_id: missing; text: string_too_long (max_length 16384)`: the argument and the rule, never the value."""
    said = []
    for err in e.errors(include_url=False, include_context=True, include_input=False)[:5]:
        rule = " ".join(
            f"{k} {v}" for k, v in (err.get("ctx") or {}).items() if isinstance(v, int | float)
        )
        said.append(f"{str(err['loc'][0]) if err['loc'] else '?'}: {err['type']}" + (f" ({rule})" if rule else ""))  # fmt: skip
    return "; ".join(dict.fromkeys(said))


async def record(state: Any, who: AuthContext, tool: str | None, detail: dict[str, Any]) -> None:
    """Never raises: the caller's own error is what it has to see."""
    try:
        seen = getattr(state, "mcp_refused", None)
        if seen is None:
            seen = state.mcp_refused = (RateLimiter(ROWS_PER_MIN, 60.0), {})
        limiter, left_out = seen
        if limiter.try_acquire(who.agent_id) > 0:
            left_out[who.agent_id] = left_out.get(who.agent_id, 0) + 1
            return
        if n := left_out.pop(who.agent_id, 0):
            detail = {**detail, "refused_before_and_not_recorded": n}
        async with state.db.write() as c:
            await audit(c, who.agent_id, f"mcp.{tool or 'unknown'}", None, detail, ok=False)
    except Exception:
        log.exception("a refused call could not be recorded")


async def too_large(state: Any, who: AuthContext, limit: int, receive: Any = None) -> None:
    """A request over the public size limit. `receive` where nothing was read of it yet: the tool's name stands near its start."""
    from hub.mcp.tools import REGISTRY  # here, not at the top: tools is built on much of the hub

    start = b""
    if receive is not None:
        with contextlib.suppress(
            TimeoutError
        ):  # a client that only announced a body is not waited for
            async with asyncio.timeout(1):
                start = (await receive()).get("body", b"")[:4096]
    names = [m.decode() for m in _NAME.findall(start)]
    tool = next((n for n in names if n in REGISTRY), None)
    await record(state, who, tool, {"error": f"413: request over {limit} bytes"})


def tight(result: Any) -> Any:
    """The text half of an answer without the line breaks and indents the SDK writes (a quarter of what an app pays that reads only
    that half). Only what the SDK wrote so: a tool's own text, and a picture, stay as they are."""
    for i, block in enumerate(getattr(result, "content", None) or []):
        if isinstance(block, TextContent) and block.text[:2] in ("{\n", "[\n"):
            with contextlib.suppress(ValueError):
                said = json.dumps(json.loads(block.text), ensure_ascii=False, separators=(",", ":"))
                result.content[i] = block.model_copy(update={"text": said})
    return result


class AuditedServer(MCPServer):
    _offer: tool_lists.Offer | None = None
    cloud = True  # a reduced tool set (hub/mcp/hub sets False for the full one)

    async def offer(self) -> tool_lists.Offer:
        """The tools as listed. They are fixed once the server is built, so this is worked out once."""
        if self._offer is None:
            from hub.mcp import (
                owner_view,  # it registers its tools on the module that imports this one
            )

            # the tools of the owner's grant are no news to anybody: a connector without the scope must not hear of them
            every = await self.list_tools()
            self._offer = tool_lists.offer(
                t for t in every if owner_view.listed(t.name, None, self.cloud)
            )
        return self._offer

    async def _handle_list_tools(self, ctx: Any, params: Any) -> Any:
        """Every tools/list goes through here: which connector asked, and what it was given."""
        from hub.mcp import owner_view

        listed = await super()._handle_list_tools(ctx, params)
        who = ctx.request.scope.get("hub_auth") if ctx.request is not None else None
        listed.tools = [t for t in listed.tools if owner_view.listed(t.name, who, self.cloud)]
        if (
            self.cloud
            and ctx.request is not None
            and who
            and not await cloud_members.shown(ctx.request.scope["hub_app"].state.db, who.agent_id)
        ):
            listed.tools = [t for t in listed.tools if t.name not in cloud_members.TOOLS]
        if ctx.request is not None and (who := ctx.request.scope.get("hub_auth")):
            await tool_lists.answered(ctx.request.scope["hub_app"].state, who, await self.offer())
        return listed

    async def call_tool(self, name: str, arguments: dict[str, Any], context: Any = None) -> Any:
        try:
            return tight(await super().call_tool(name, arguments, context))
        except ToolError as e:
            wrong = e.__cause__
            known = self._tool_manager.get_tool(name) is not None
            # a call that reached its tool is audited there (hub/mcp/tools.py)
            if context is not None and (
                not known
                or (isinstance(wrong, ValidationError) and not isinstance(e, UnexpectedToolError))
            ):
                said = f"arguments refused: {_why(wrong)}" if known else "no such tool here"  # type: ignore[arg-type]
                detail: dict[str, Any] = {"error": said}
                given = sorted(k for k in arguments if _WORD.fullmatch(k))[:12]
                if known:
                    detail["given"] = (
                        given  # the names it used: `id` for `attachment_id` explains itself
                    )
                asked = arguments.get(personas.PARAM)
                if isinstance(asked, str) and personas.NAME.fullmatch(asked):
                    detail["persona"] = asked  # as it said; not looked up
                await record(
                    app_of(context).state,
                    request_of(context).scope["hub_auth"],
                    name if _WORD.fullmatch(name) else None,
                    detail,
                )
            raise
