"""IDEA-CHAIN: a task from the scratch pad that stands still is not left to stand.

    nobody starts it       after AGAIN_MIN its holder is rung again; then another member of the team who is there gets it and is
                           rung once more; then Ayman is told, once
    handed in, nobody      its holder is rung once: complete it, or name a reviewer
    named to check it
    blocked on a team that Ayman is told, once: nobody there will end that wait
    is stopped, or on an
    agent that is gone

A step is written before it is taken: a hub that stops in between leaves a step out, it never takes one twice. A step that fails
TRIES times ends at Ayman. Only cards of notes written since the switch was turned on: what stood before is left alone.

A blocked task is otherwise the blocker pass's and the blocked clock's, work in progress is forgotten.py's. Off unless `idea_chain`
is on (HUB_IDEA_CHAIN, or hub_state `idea_chain_mode` on|off, which wins). For cards from the pad it also gives a wait on Ayman its
second try (hub.console.blocker_pass), unless that is switched off; for every other card that keeps its own switch."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.conn import Database
from hub.items.store import iso, when
from hub.limits import Limits
from hub.messages import attention, system_posts
from hub.teams import assignable, blockers, pipeline

log = logging.getLogger("hub.idea_chain")

DEFAULT = False  # set from the settings when the hub starts
MODE_KEY = "idea_chain_mode"
KEY = "idea-chain:"  # + <card>:<state> -> {"step", "at"}
AGAIN_MIN = 20
TRIES = 3  # a step that fails this often: Ayman is told instead
TELL, DONE_WITH = (
    3,
    4,
)  # the step that tells him; after it nothing more happens to this card in this state
SINCE_KEY = "idea-chain:since"


async def on(db: Database) -> bool:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
    return row["value"] == "on" if row and row["value"] in ("on", "off") else DEFAULT


async def _since(db: Database) -> str | None:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (SINCE_KEY,))
    return row["value"] if row else None


async def pad_card(db: Database, task_id: str) -> bool:
    """A card of the chain: the switch is on, and it came from a note written since."""
    if not await on(db) or not (since := await _since(db)):
        return False
    return bool(
        await db.fetchone(
            "SELECT 1 FROM scratch_routes r JOIN scratch_notes n ON n.id=r.note_id WHERE r.task_id=? AND n.created_at>=?",
            (task_id, since),
        )
    )


_STANDING = (
    "SELECT t.message_id AS task, t.state, t.assignee_id AS holder, t.team_id, t.title, t.updated_at, s.value AS kept"
    " FROM scratch_routes r JOIN scratch_notes n ON n.id=r.note_id JOIN tasks t ON t.message_id=r.task_id"
    " LEFT JOIN teams m ON m.id=t.team_id JOIN agents a ON a.id=t.assignee_id AND a.trust_tier!='owner'"
    " LEFT JOIN hub_state s ON s.key=? || t.message_id || ':' || t.state"
    " WHERE n.created_at>=? AND r.state='sent' AND t.state IN ('submitted','review') AND COALESCE(m.status,'running')='running'"
    " AND NOT EXISTS (SELECT 1 FROM task_blockers b WHERE b.task_id=t.message_id AND b.resolved_at IS NULL)"
    " AND NOT (t.state='review' AND EXISTS (SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.sha=''))"
)
# a wait that nobody will end
_DEAD = (
    "SELECT b.id, t.title FROM scratch_routes r JOIN scratch_notes n ON n.id=r.note_id JOIN tasks t ON t.message_id=r.task_id"
    " JOIN task_blockers b ON b.task_id=t.message_id AND b.resolved_at IS NULL"
    " LEFT JOIN teams m ON b.on_kind='team' AND m.id=b.on_id LEFT JOIN agents a ON b.on_kind='agent' AND a.id=b.on_id"
    " WHERE n.created_at>=? AND r.state='sent' AND t.state IN ('input_required','review')"
    " AND (m.status IN ('stopped','archived') OR a.revoked_at IS NOT NULL)"  # a paused team comes back
    " AND NOT EXISTS (SELECT 1 FROM hub_state s WHERE s.key=? || b.id)"
)


async def turn(db: Database, state: Any, now: datetime | None = None) -> None:
    if not await on(db):
        if await _since(db):  # off: the next time on starts from then
            async with db.write() as c:
                await c.execute("DELETE FROM hub_state WHERE key=?", (SINCE_KEY,))
        return
    now = now or datetime.now(UTC)
    if not (since := await _since(db)):
        since = iso(now)
        async with db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO hub_state(key, value, updated_at) VALUES (?,?,?)",
                (SINCE_KEY, since, since),
            )
    if await Limits.is_paused(db):
        return
    for r in await db.fetchall(_STANDING, (KEY, since)):
        try:
            await _one(db, state, r, now)
        except Exception:  # noqa: BLE001  one card never holds up the others
            log.exception("not followed up", extra={"task": r["task"]})
    for r in await db.fetchall(_DEAD, (since, f"{KEY}dead:")):
        try:
            await _keep(db, f"{KEY}dead:{r['id']}", "told", now)
            await _tell(db, state, f"From your scratch pad, a task waits for somebody who will not come: {r['title']}", r["id"])  # fmt: skip
        except Exception:  # noqa: BLE001
            log.exception("not told", extra={"blocker": r["id"]})


async def _keep(db: Database, key: str, value: str, now: datetime) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value, iso(now)),
        )


async def _one(db: Database, state: Any, r: Any, now: datetime) -> None:
    kept = json.loads(r["kept"]) if r["kept"] else {"step": 0, "at": r["updated_at"]}
    step, since = kept["step"], when(kept["at"])
    if step >= DONE_WITH or since is None or now - since < timedelta(minutes=AGAIN_MIN):
        return
    key = f"{KEY}{r['task']}:{r['state']}"
    first, fails = kept.get("first") or r["holder"], kept.get("fails", 0)

    async def write(at_step: int, failed: int) -> None:
        await _keep(db, key, json.dumps({"step": at_step, "at": iso(now), "first": first, "fails": failed}), now)  # fmt: skip

    mate = await _teammate(db, r, first) if step == 1 and r["state"] == "submitted" else None
    after = (
        DONE_WITH
        if r["state"] == "review" or step == TELL or (step == 1 and not mate)
        else step + 1
    )
    await write(after, fails)  # before acting: a restart in between never acts twice
    try:
        if r["state"] == "review" and step != TELL:
            await _ring(db, state, r, f"Card {r['task']} is in review and nobody was asked to check it: complete it, or name a reviewer.")  # fmt: skip
        elif step in (0, 2):
            await _ring(db, state, r, f"Card {r['task']} waits for you and is not started: take it up, or say on it why not.")  # fmt: skip
        elif step == 1 and mate:
            await pipeline.reassign(db, state, blockers.HUB, r["task"], mate)
        else:
            what = "nobody has checked" if r["state"] == "review" else "nobody has picked up"
            await _tell(db, state, f"From your scratch pad, {what}: {r['title']}", r["task"])
    except Exception:
        # refused or broken: it counts, and in the end it is Ayman's
        await write(TELL if fails + 1 >= TRIES else step, fails + 1)
        raise


async def _tell(db: Database, state: Any, text: str, ref: str) -> None:
    await system_posts.notify_owner(
        db,
        getattr(state, "notifier", None),
        text,
        {"alert": f"pad-waits:{ref}"},
        cls=attention.REPORT,
    )


async def _teammate(db: Database, r: Any, first: str) -> str | None:
    """Another member who can take work and is there: never the one who has it, nor the one who had it first."""
    if r["team_id"] is None:
        return None
    for x in await db.fetchall(
        f"SELECT {assignable.COLUMNS}, p.status FROM team_members m JOIN agents a ON a.id=m.agent_id"  # noqa: S608
        " LEFT JOIN presence p ON p.agent_id=a.id WHERE m.team_id=? AND m.removed_at IS NULL AND a.id NOT IN (?,?)"
        " AND a.trust_tier!='owner' ORDER BY m.position, a.id",
        (r["team_id"], r["holder"], first),
    ):
        if x["status"] not in (None, "offline") and assignable.assignable_agent(dict(x), True):
            return x["id"]
    return None


async def _ring(db: Database, state: Any, r: Any, text: str) -> None:
    async with db.write() as c:
        room, seq = await system_posts.insert_agent(
            c, r["holder"], text, {"kind": "pad_waits", "task_id": r["task"]}
        )
    notifier = getattr(state, "notifier", None)
    if notifier is not None and seq is not None:
        await notifier.publish(room, seq, [r["holder"]])
