"""NATIVE-FIRST P3: a Claude Code permission prompt on Ayman's phone (HUB_PERMISSION_ASK_MIN > 0, with HUB_ASK_OWNER=1).

The plugin's PermissionRequest hook posts what is about to be asked; it goes to Ayman as an ordinary question (ask_owner) with
fixed options. Only his own tap in the console allows or denies anything: the default and a timeout say "ask at the terminal",
and the hook then prints nothing, so Claude Code's own prompt appears. No message is sent to the agent: the hook reads the
answer itself, and an allowance exists only for the request that asked."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.rooms.errors import HubError
from hub.teams import ask_owner

ONCE, ALWAYS, DENY, TERMINAL = (
    "Allow once",
    "Always allow this exact command",
    "Deny",
    "Ask at the terminal",
)
HOOK_REPLY = "hook"  # in reply_message_id: nobody is messaged
DETAIL_MAX = 400

router = APIRouter(tags=["permission-asks"])


class Wanted(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,80}$")
    # the WHOLE request, one line: what cannot be shown whole is not offered (the hook decides)
    detail: str = Field(min_length=1, max_length=DETAIL_MAX)
    exact: bool = False  # may an "always" rule name exactly this?


def _minutes(request: Request, ctx: AuthContext) -> int:
    minutes = request.app.state.settings.permission_ask_min
    if not minutes or not ask_owner.ON:
        raise HubError(404, "permission questions are off on this hub")
    if ctx.tier not in ("owner", "local"):
        raise HubError(403, "only the owner's own sessions ask for permission this way")
    return minutes


@router.post("/v1/permission-asks", status_code=201)
async def create(
    body: Wanted,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    minutes = _minutes(request, ctx)
    options = [ONCE, *([ALWAYS] if body.exact else []), DENY, TERMINAL]
    got = await ask_owner.create(
        db,
        request.app.state,
        ctx,
        f"{ctx.agent_id} wants to run {body.tool}: {body.detail}",
        options,
        TERMINAL,
        minutes,
        reply=HOOK_REPLY,
    )
    ask_owner.hook_seen(request.app.state, got["ask_id"])
    return {"ask_id": got["ask_id"], "wait_s": minutes * 60}


@router.get("/v1/permission-asks/{ask_id}")
async def read(
    ask_id: str,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    _minutes(request, ctx)
    r = await db.fetchone(
        "SELECT answer, answered_by FROM owner_asks WHERE id=? AND asker_id=? AND reply_message_id=?",
        (ask_id[:64], ctx.agent_id, HOOK_REPLY),
    )
    if r is None:
        raise HubError(404, "no such permission question")
    ask_owner.hook_seen(request.app.state, ask_id[:64])
    return {"answered_by": r["answered_by"], "answer": r["answer"]}
