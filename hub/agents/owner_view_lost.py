"""WIDGET-ACCESS: a new approval of a connector writes its scopes afresh, and no approval page can give `hub:owner_view`, so it
goes (closed, on purpose). It must not go silently: Ayman is told once, and the refusal the widget gets says why, until he grants
it again."""

from __future__ import annotations

from typing import Any

from hub.db.conn import Database
from hub.db.util import now
from hub.messages import attention, system_posts

KEY = "owner_view_lost:"
SAID = "The widgets lost their access after the Claude app was connected again."
REFUSED = "missing scope hub:owner_view"


async def noted(c: Any, agent_id: str) -> None:
    """Inside the approval's own transaction."""
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,'1',?,'oauth')"
        " ON CONFLICT(key) DO UPDATE SET updated_at=excluded.updated_at",
        (KEY + agent_id, now()),
    )
    await system_posts.dispatch_owner(
        c,
        f"{SAID} To give it back: scripts/prod.sh hub agent grant {agent_id} hub:owner_view (it lists the live sign-ins and asks for --yes)",
        {"alert": "owner_view_lost"},
        cls=attention.ACTIVITY,
        expires=False,
    )


async def cleared(c: Any, agent_id: str) -> None:
    await c.execute("DELETE FROM hub_state WHERE key=?", (KEY + agent_id,))


async def refusal(db: Database, agent_id: str) -> str:
    if await db.fetchone("SELECT 1 FROM hub_state WHERE key=?", (KEY + agent_id,)):
        return f"{REFUSED}: {SAID[0].lower()}{SAID[1:-1]}; Ayman gives it back in the hub"
    return REFUSED
