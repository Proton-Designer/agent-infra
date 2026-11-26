"""TASK-232: presence from evidence. The Claude Code plugin's hooks post a state word when the session works, goes idle, waits on a
permission prompt or stops; no text of any kind. An agent's identity is its token, so it can only speak for itself.
Off unless HUB_HOOK_PRESENCE=1; with it off nothing is stored and rows left from before are dropped at start."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.auth.tokens import in_seconds
from hub.db.conn import Database
from hub.db.util import now

STALE_S = 600  # a "working" beacon older than this proves nothing: the card is greyed
BLOCKED_MAX_S = (
    4 * 3600
)  # a prompt is silent, but a session that died at one must not stay "blocked": then unknown
CARD_AFTER_S = 120  # a permission prompt this old gets a card for Ayman
router = APIRouter(tags=["presence"])


class Beacon(BaseModel):
    model_config = ConfigDict(extra="forbid")  # a state word and nothing else
    state: Literal["working", "idle", "blocked_permission", "stopped"]


async def record(db: Database, agent_id: str, state: str) -> None:
    ts = now()
    async with db.write() as c:
        await c.execute(
            "INSERT INTO agent_beacons(agent_id, state, at, since) VALUES (:a, :s, :t, :t)"
            " ON CONFLICT(agent_id) DO UPDATE SET at=:t,"
            " since=CASE WHEN state=:s THEN since ELSE :t END, state=:s",
            {"a": agent_id, "s": state, "t": ts},
        )


@router.post("/v1/agents/me/beacon")
async def post_beacon(
    body: Beacon,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not request.app.state.settings.hook_presence:
        return {"enabled": False}  # the hook stops asking for a while
    await record(db, ctx.agent_id, body.state)
    if body.state != "stopped":
        await request.app.state.presence.heartbeat(ctx.agent_id)
    return {"enabled": True}


def local_hhmm(ts: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M")


async def long_waits(db: Database) -> list[tuple[str, str]]:
    """(agent id, since) of every permission prompt older than CARD_AFTER_S: what Home shows under Needs you. Read from the
    owner's own page only (nothing is posted anywhere agents read), one entry per agent, gone with the next beacon."""
    rows = await db.fetchall(
        "SELECT b.agent_id, b.since FROM agent_beacons b JOIN agents a ON a.id=b.agent_id"
        " WHERE b.state='blocked_permission' AND b.since <= ? AND b.at > ? AND a.revoked_at IS NULL ORDER BY b.agent_id",
        (in_seconds(-CARD_AFTER_S), in_seconds(-BLOCKED_MAX_S)),
    )
    return [(r["agent_id"], r["since"]) for r in rows]


async def forget(db: Database) -> None:
    async with db.write() as c:
        await c.execute("DELETE FROM agent_beacons")
