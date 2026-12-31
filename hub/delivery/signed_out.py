"""SIGNED-OUT-HOLD: a session whose Claude login ended fails every turn a ring starts. The plugin's StopFailure hook says so
with the agent's own token, and its first turn that works says the opposite. In between, the dispatcher keeps the agent's wake
(wake_held, so a restart keeps it) instead of spending it; the return releases it at once. Messages are unread all along.

The word lapses after TTL_S: a hook that never says "back" must not silence an agent for good. A ring into a session that is
still signed out then costs one failed turn, and that turn says it again."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.db.util import now

KEY = "signed_out:"
TTL_S = 6 * 3600
RECHECK_S = 300.0
router = APIRouter(tags=["presence"])


class SignIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ok: bool


async def mark(db: Database, agent_id: str, ok: bool, at: float | None = None) -> None:
    async with db.write() as c:
        if ok:
            gone = await c.execute("DELETE FROM hub_state WHERE key=?", (KEY + agent_id,))
            if gone.rowcount:  # what waited for it goes now, not at its next look
                await c.execute("UPDATE wake_held SET due=0 WHERE agent_id=?", (agent_id,))
            return
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?, 'signin')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (KEY + agent_id, str(time.time() if at is None else at), now()),
        )


async def holds(db: Database, agent_id: str, at: float) -> bool:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (KEY + agent_id,))
    return row is not None and at - float(row["value"]) < TTL_S


@router.post("/v1/agents/me/sign-in")
async def post_sign_in(
    body: SignIn,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, bool]:
    await mark(db, ctx.agent_id, body.ok)  # its token: it can only speak for itself
    return {"ok": True}
