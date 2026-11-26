"""TASK-232: presence from evidence. The Claude Code plugin's hooks post a state word when the session works, goes idle, waits on a
permission prompt or stops; no text of any kind. An agent's identity is its token, so it can only speak for itself.
Off unless HUB_HOOK_PRESENCE=1; with it off nothing is stored and rows left from before are dropped at start."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.auth.tokens import in_seconds
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id, now

log = logging.getLogger("hub.hook_presence")
STALE_S = 600  # a working/idle beacon older than this proves nothing: the card is greyed
CARD_AFTER_S = 120  # a permission prompt this old gets a card for Ayman
ALERT = "permission_wait"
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
            " since=CASE WHEN state=:s THEN since ELSE :t END,"
            # any other state ends the wait: the card is no longer open
            " card_message_id=CASE WHEN :s='blocked_permission' THEN card_message_id ELSE NULL END,"
            " state=:s",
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


async def raise_cards(db: Database) -> list[str]:
    """One #ops notice per permission wait older than CARD_AFTER_S (Home shows it under Needs you while the wait lasts)."""
    raised: list[str] = []
    async with db.write() as c:
        async with c.execute(
            "SELECT b.agent_id, b.since FROM agent_beacons b JOIN agents a ON a.id=b.agent_id"
            " WHERE b.state='blocked_permission' AND b.card_message_id IS NULL AND b.since <= ? AND a.revoked_at IS NULL",
            (in_seconds(-CARD_AFTER_S),),
        ) as cur:
            waiting = await cur.fetchall()
        for r in waiting:
            mid = new_id()
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at)"
                " VALUES (?, 'room-ops', 'system', 'system', ?, ?, ?)",
                (
                    mid,
                    f"{r['agent_id']} waits on a permission prompt since {local_hhmm(r['since'])}",
                    f'{{"alert": "{ALERT}"}}',
                    now(),
                ),
            )
            await c.execute(
                "UPDATE agent_beacons SET card_message_id=? WHERE agent_id=?", (mid, r["agent_id"])
            )
            await audit(c, None, "presence.permission_wait", r["agent_id"], None)
            raised.append(r["agent_id"])
    return raised


async def open_cards(db: Database) -> set[str]:
    rows = await db.fetchall(
        "SELECT card_message_id AS id FROM agent_beacons WHERE card_message_id IS NOT NULL"
    )
    return {r["id"] for r in rows}


async def forget(db: Database) -> None:
    async with db.write() as c:
        await c.execute("DELETE FROM agent_beacons")


async def loop(db: Database, every_s: float = 30.0) -> None:
    while True:
        try:
            await raise_cards(db)
        except Exception:
            log.exception("permission cards failed")
        await asyncio.sleep(every_s)
