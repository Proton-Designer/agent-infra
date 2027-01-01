"""SIGNED-OUT-HOLD: a session whose Claude login ended fails every turn a ring starts. The plugin's StopFailure hook says so
with the agent's own token, and its first turn that works says the opposite. In between, the dispatcher keeps the agent's wake
(wake_held, so a restart keeps it) instead of spending it; the return releases it at once. Messages are unread all along.

The word lapses after RETRY_S. After a new login nothing may start a turn by itself (the session sits at its prompt), so the
lapse releases what waited and rings for what is unread. A session that is still signed out costs one failed turn, which says
it again; one that works reads its messages."""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict

from hub.auth.deps import AuthContext, current_agent, get_db
from hub.db.conn import Database
from hub.db.util import now

KEY = "signed_out:"
RETRY_S = 20 * 60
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
    return row is not None and at - float(row["value"]) < RETRY_S


async def marked(db: Database, at: float) -> set[str]:
    """Every agent whose word still holds."""
    rows = await db.fetchall("SELECT key, value FROM hub_state WHERE key LIKE ?", (KEY + "%",))
    return {r["key"].removeprefix(KEY) for r in rows if at - float(r["value"]) < RETRY_S}


async def lapse(db: Database, at: float) -> list[str]:
    """Forgets every word older than RETRY_S and releases what waited for it. Returns the agents with no wake waiting: theirs
    went into the turn that failed, so their unread mail has to be rung for anew."""
    old = "SELECT key FROM hub_state WHERE key LIKE ? AND CAST(value AS REAL) <= ?"
    args = (KEY + "%", at - RETRY_S)
    if not await db.fetchall(old, args):  # nearly always: no write
        return []
    bare: list[str] = []
    async with db.write() as c:
        for row in list(await (await c.execute(old, args)).fetchall()):
            await c.execute("DELETE FROM hub_state WHERE key=?", (row[0],))
            agent_id = row[0].removeprefix(KEY)
            held = await c.execute("UPDATE wake_held SET due=0 WHERE agent_id=?", (agent_id,))
            if not held.rowcount:
                bare.append(agent_id)
    return bare


@router.post("/v1/agents/me/sign-in")
async def post_sign_in(
    body: SignIn,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, bool]:
    await mark(db, ctx.agent_id, body.ok)  # its token: it can only speak for itself
    return {"ok": True}
