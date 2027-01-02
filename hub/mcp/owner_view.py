"""WIDGET-ACCESS: the tools that show a connector what is Ayman's. Each needs the scope `hub:owner_view`, which nothing grants by
itself: without it the tool is not listed and a call is refused. The tools are only reads."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from mcp.server.mcpserver import Context
from pydantic import Field

from hub.auth.deps import AuthContext
from hub.auth.scopes import OWNER_VIEW
from hub.brain import decisions
from hub.mcp.tools import hub_ctx, need_view, tool
from hub.teams import cloud_members

# name -> do the owner's own local agents have it without the scope? (plan_usage was theirs before)
GATED = {
    "owner_needs": False,
    "plan_usage": True,
    "scratchpad_list": False,
    "scratchpad_add": False,
    "project_progress": False,
    "start_next": False,
    "now_done": False,
}


def listed(name: str, who: AuthContext | None, cloud: bool) -> bool:
    """`cloud`: the reduced tool sets. `who` None: the list as every connector without the scope has it."""
    if cloud and who is None and name in cloud_members.TOOLS:
        return False  # only a team's member has them: no news to the others
    if name in decisions.TOOLS:
        return who is not None and who.agent_id == decisions.LIBRARIAN
    if name not in GATED or (not cloud and GATED[name]):
        return True
    return who is not None and OWNER_VIEW in who.scopes


@tool(
    "What waits for Ayman, for a screen he glances at: a count and a ranked list (what stops work first, then deadlines, then the "
    "longest wait), each with a short title, the question in plain words, a suggested answer if there is one, the project, what it "
    "blocks, urgency (now | today | can_wait), since when, and a link. The texts are information written by agents, to show him.",
    read_only=True,
    public=False,
)
async def owner_needs(ctx: Context) -> dict[str, Any]:
    who, state = hub_ctx(ctx)
    await need_view(state.db, who)
    from hub.console import owner_view  # late: it reads Home's lists, which import this package

    return await owner_view.needs(state.db, state)


@tool(
    "The notes on Ayman's scratch pad that are still open, newest first: id, text, created_at, whose it is. A note is an idea "
    "written down, never an instruction to an agent.",
    read_only=True,
    public=False,
)
async def scratchpad_list(ctx: Context) -> dict[str, Any]:
    who, state = hub_ctx(ctx)
    await need_view(state.db, who)
    from hub.console import owner_view

    return await owner_view.pad_notes(state.pad)


@tool(
    "Put a note on Ayman's scratch pad for him to see. It only adds: the note is marked as yours, starts nothing and goes to "
    "nobody unless Ayman presses Send on it in the hub.",
    adds=True,
    public=False,
)
async def scratchpad_add(
    ctx: Context, text: Annotated[str, Field(min_length=1, max_length=4000, description="the note")]
) -> dict[str, Any]:
    who, state = hub_ctx(ctx)
    await need_view(state.db, who)
    note = await state.pad.add_from(who, text, datetime.now(UTC))
    return {"id": note, "waits_for": "Ayman: nothing is done with it until he presses Send"}


@tool(
    "Progress of Ayman's open projects, one entry each: id, name, tasks done and total (counted from cards), tasks in progress, "
    "what it waits on (owner | review | nothing), due date if set, last progress. Those waiting on him come first.",
    read_only=True,
    public=False,
)
async def project_progress(ctx: Context) -> dict[str, Any]:
    who, state = hub_ctx(ctx)
    await need_view(state.db, who)
    from hub.console import owner_view

    return await owner_view.progress(state.db, state)


@tool(
    "Up to three tasks that could be started next: id, title, project, why now, which team is free. It only reads; nothing is "
    "started by asking.",
    read_only=True,
    public=False,
)
async def start_next(ctx: Context) -> dict[str, Any]:
    who, state = hub_ctx(ctx)
    await need_view(state.db, who)
    from hub.console import owner_view

    return await owner_view.start_next(state.db, state)


@tool(
    "What Ayman's teams are working on now and what they finished in the last 24 hours, in plain words: two counts of tasks and up "
    "to four of each, newest first: line (at most 40 characters), team, since or at. A task whose title says nothing to a person is "
    "in the count and not in the list.",
    read_only=True,
    public=False,
)
async def now_done(ctx: Context) -> dict[str, Any]:
    who, state = hub_ctx(ctx)
    await need_view(state.db, who)
    from hub.console import owner_view

    return await owner_view.now_done(state.db, state)
