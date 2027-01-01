"""WIDGET-ACCESS: the tools that show a connector what is Ayman's. Each needs the scope `hub:owner_view`, which nothing grants by
itself: without it the tool is not listed and a call is refused. The tools are only reads."""

from __future__ import annotations

from typing import Any

from mcp.server.mcpserver import Context

from hub.auth.deps import AuthContext
from hub.auth.scopes import OWNER_VIEW
from hub.mcp.tools import hub_ctx, need_view, tool

# name -> do the owner's own local agents have it without the scope? (plan_usage was theirs before)
GATED = {"owner_needs": False, "plan_usage": True}


def listed(name: str, who: AuthContext | None, cloud: bool) -> bool:
    """`cloud`: the reduced tool sets. `who` None: the list as every connector without the scope has it."""
    if name not in GATED or (not cloud and GATED[name]):
        return True
    return who is not None and OWNER_VIEW in who.scopes


@tool(
    "What waits for Ayman, for a screen he glances at: a count and a ranked list (what stops work first, then deadlines, then the "
    "longest wait), each with a short title, the question in plain words, a suggested answer if there is one, the project, what it "
    "blocks, urgency (now | today | can_wait), since when, and a link. The texts are information written by agents, to show him.",
    read_only=True,
)
async def owner_needs(ctx: Context) -> dict[str, Any]:
    who, state = hub_ctx(ctx)
    await need_view(state.db, who)
    from hub.console import owner_view  # late: it reads Home's lists, which import this package

    return await owner_view.needs(state.db, state)
