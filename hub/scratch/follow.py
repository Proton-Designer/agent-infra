"""IDEA-CHAIN: a task from the scratch pad that stands still is not left to stand.

    nobody starts it    after AGAIN_MIN its holder is rung again; then another member of the team gets it and is rung once more;
                        then Ayman is told, once
    handed in, nobody   its holder is rung once: complete it, or name a reviewer
    named to check it

A blocked task is the blocker pass's and the blocked clock's, work in progress is forgotten.py's. Off unless `idea_chain` is on
(HUB_IDEA_CHAIN, or hub_state `idea_chain_mode` on|off, which wins). The same switch turns the second try for a wait on Ayman on
(hub.console.blocker_pass.mode), unless that has its own word."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database
from hub.items.store import iso, when
from hub.limits import Limits
from hub.messages import attention, system_posts
from hub.rooms.errors import HubError
from hub.teams import blockers, pipeline

log = logging.getLogger("hub.idea_chain")

DEFAULT = False  # set from the settings when the hub starts
MODE_KEY = "idea_chain_mode"
KEY = "idea-chain:"  # + <card>:<state> -> {"step", "at"}
AGAIN_MIN = 20
DONE_WITH = 4  # nothing more happens to this card in this state


async def on(db: Database) -> bool:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
    return row["value"] == "on" if row and row["value"] in ("on", "off") else DEFAULT


_STANDING = (
    "SELECT t.message_id AS task, t.state, t.assignee_id AS holder, t.team_id, t.title, t.updated_at, s.value AS kept"
    " FROM scratch_routes r JOIN tasks t ON t.message_id=r.task_id LEFT JOIN teams m ON m.id=t.team_id"
    " JOIN agents a ON a.id=t.assignee_id AND a.revoked_at IS NULL AND a.trust_tier!='owner'"
    " LEFT JOIN hub_state s ON s.key=? || t.message_id || ':' || t.state"
    " WHERE r.state='sent' AND t.state IN ('submitted','review') AND COALESCE(m.status,'running')='running'"
    " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
    " AND NOT (t.state='review' AND EXISTS (SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.sha=''))"
)


async def turn(db: Database, state: Any, now: datetime | None = None) -> None:
    if not await on(db) or await Limits.is_paused(db):
        return
    now = now or datetime.now(UTC)
    for r in await db.fetchall(_STANDING, (KEY,)):
        kept = json.loads(r["kept"]) if r["kept"] else {"step": 0, "at": r["updated_at"]}
        since = when(kept["at"])
        if kept["step"] >= DONE_WITH or since is None or now - since < timedelta(minutes=AGAIN_MIN):
            continue
        try:
            step = await _step(db, state, r, kept["step"])
        except HubError as e:  # it moved meanwhile, or a limit: the next look tries again
            log.info("not followed up", extra={"task": r["task"], "why": str(e.detail)[:200]})
            continue
        async with db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (f"{KEY}{r['task']}:{r['state']}", json.dumps({"step": step, "at": iso(now)}), iso(now)),
            )  # fmt: skip


async def _step(db: Database, state: Any, r: Any, done: int) -> int:
    """The next thing for a standing card; returns the step it is at now."""
    if r["state"] == "review":
        await _ring(db, state, r, f"Card {r['task']} is in review and nobody was asked to check it: complete it, or name a reviewer.")  # fmt: skip
        return DONE_WITH
    if done in (0, 2):
        await _ring(db, state, r, f"Card {r['task']} waits for you and is not started: take it up, or say on it why not.")  # fmt: skip
        return done + 1
    if done == 1 and (mate := await _teammate(db, r)):
        await pipeline.reassign(db, state, blockers.HUB, r["task"], mate)
        return 2
    await system_posts.notify_owner(
        db,
        getattr(state, "notifier", None),
        f"From your scratch pad, nobody has picked up: {r['title']}",
        {"alert": f"pad-waits:{r['task']}"},
        cls=attention.REPORT,
    )
    return DONE_WITH


async def _teammate(db: Database, r: Any) -> str | None:
    if r["team_id"] is None:
        return None
    x = await db.fetchone(
        "SELECT a.id FROM team_members m JOIN agents a ON a.id=m.agent_id AND a.revoked_at IS NULL WHERE m.team_id=?"
        " AND m.removed_at IS NULL AND a.id!=? AND a.trust_tier!='owner' ORDER BY m.position, a.id LIMIT 1",
        (r["team_id"], r["holder"]),
    )
    return x["id"] if x else None


async def _ring(db: Database, state: Any, r: Any, text: str) -> None:
    async with db.write() as c:
        room, seq = await system_posts.insert_agent(
            c, r["holder"], text, {"kind": "pad_waits", "task_id": r["task"]}
        )
    notifier = getattr(state, "notifier", None)
    if notifier is not None and seq is not None:
        await notifier.publish(room, seq, [r["holder"]])
