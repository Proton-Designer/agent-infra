"""NIGHT-8 (item 14, ~/dev/agent-hub-night/designs/14-cloud-platforms.md steps 1 to 3): Claude Code cloud sessions.

A start is the `routine` wake's POST; it answers with the session's id, which is kept here so the next ring can go INTO that
session (wake `cloud_session`: `claude -p "<fixed line>" --cloud <id>` on the Mini) instead of starting another.

Limits hold for every start: LIVE_MAX sessions at once, HOUR_MAX starts an hour, none while the plan says it is short. A session
is live until the hub has heard nothing from its agent for SILENT_S; then a card that was started in it goes back to waiting.

What the hub does BY ITSELF with cloud sessions (follow-ups, starting one for a card) is OFF until the switch in Settings is on.
A `routine` wake an admin set on an agent keeps working as before, inside the limits. Kept in hub_state: no table of its own."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now as stamp
from hub.delivery import tasks as dtasks

SWITCH_KEY = "cloud_sessions"  # "on" | anything else = off
LIST_KEY = "cloud_session_list"
NODE_KEY = "cloud_node"  # which hub-node sends follow-ups: the machine that is signed in to the same Claude account
DEFAULT_NODE = "node-mini"
LIVE_MAX, HOUR_MAX = 3, 10
SILENT_S = 2 * 3600
TRY_AGAIN_S = 600.0  # a ring that a limit refused is looked at again after this
starting = asyncio.Lock()  # one start for a card at a time: two would each count without the other
SESSION_ID = re.compile(r"^(session|cse)_[A-Za-z0-9]{8,64}$")
COST = "Each cloud session uses the same Claude plan limit as the local teams. No charge for the machine."


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def enabled(db: Database) -> bool:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (SWITCH_KEY,))
    return bool(row) and row["value"] == "on"


async def _put(c: Any, key: str, value: str) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, stamp()),
    )


async def set_enabled(db: Database, on: bool, actor: str) -> None:
    async with db.write() as c:
        await _put(c, SWITCH_KEY, "on" if on else "off")
        await audit(c, actor, "cloud.switch", None, {"on": on})


async def sessions(db: Database) -> list[dict[str, Any]]:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (LIST_KEY,))
    return json.loads(row["value"]) if row else []


async def last_sign(db: Database, agent_id: str) -> str:
    """When this agent last did anything with the hub; "" = never."""
    row = await db.fetchone(
        "SELECT MAX(IFNULL((SELECT MAX(last_used_at) FROM tokens WHERE agent_id=:a), ''),"
        " IFNULL((SELECT heartbeat_at FROM presence WHERE agent_id=:a), '')) AS at",
        {"a": agent_id},
    )
    return str((row and row["at"]) or "")


async def _last_sign(db: Database, s: dict[str, Any]) -> str:
    """When the hub last knew of this session: its start, or anything its agent did with the hub since."""
    return max(s["at"], await last_sign(db, s["agent"]))


async def live(db: Database, now: datetime) -> list[dict[str, Any]]:
    cut = _iso(now - timedelta(seconds=SILENT_S))
    return [s for s in await sessions(db) if not s.get("over") and await _last_sign(db, s) > cut]


async def may_start(db: Database, now: datetime, instead_of: str = "") -> str:
    """ "" = a session may be started; else a short code for the wake log and the page. `instead_of`: this agent's own session is
    the one that is replaced."""
    if len([s for s in await live(db, now) if s["agent"] != instead_of]) >= LIVE_MAX:
        return "cloud_cap"
    hour = _iso(now - timedelta(hours=1))
    if len([s for s in await sessions(db) if s["at"] > hour]) >= HOUR_MAX:
        return "cloud_rate"
    if await db.fetchone(
        "SELECT 1 FROM plan_state WHERE account='main' AND state IN ('CONSERVE','EXHAUSTED')"
    ):
        return "cloud_conserve"
    return ""


async def record_start(
    db: Database, agent_id: str, body: Any, now: datetime, card: str | None = None
) -> str | None:
    """Keeps what a fire answered. None: the answer named no session (the start still happened; nothing to follow up)."""
    sid = body.get("claude_code_session_id") if isinstance(body, dict) else None
    if not (isinstance(sid, str) and SESSION_ID.fullmatch(sid)):
        sid = ""
    entry = {"agent": agent_id, "id": sid, "card": card, "at": _iso(now)}
    async with db.write() as c:
        async with c.execute("SELECT value FROM hub_state WHERE key=?", (LIST_KEY,)) as cur:
            row = await cur.fetchone()
        day = _iso(now - timedelta(days=1))
        kept = [s for s in (json.loads(row["value"]) if row else []) if s["at"] > day]
        for s in kept:
            if s["agent"] == agent_id:
                s["over"] = True  # one session per agent is followed up: the newest
        await _put(c, LIST_KEY, json.dumps([*kept, entry][-200:]))
        await audit(c, "system", "cloud.start", agent_id, {"session": sid, "card": card})
    return sid or None


async def follow_up_to(db: Database, agent_id: str, now: datetime) -> str | None:
    """The live session of this agent that a ring can go into, when the switch is on."""
    if not await enabled(db):
        return None
    return next((s["id"] for s in await live(db, now) if s["agent"] == agent_id and s["id"]), None)


async def node(db: Database) -> str:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (NODE_KEY,))
    return row["value"] if row and row["value"] else DEFAULT_NODE


async def drop(db: Database, agent_id: str) -> None:
    """A follow-up that did not arrive: the next ring starts a fresh session."""
    async with db.write() as c:
        async with c.execute("SELECT value FROM hub_state WHERE key=?", (LIST_KEY,)) as cur:
            row = await cur.fetchone()
        kept = json.loads(row["value"]) if row else []
        for s in kept:
            if s["agent"] == agent_id:
                s["over"] = True
        await _put(c, LIST_KEY, json.dumps(kept))


async def silent_cards(db: Database, now: datetime) -> list[tuple[str, str]]:
    """(card, agent) of sessions started for a card that fell silent, each said once; only cards still in work."""
    cut = _iso(now - timedelta(seconds=SILENT_S))
    found = [
        s
        for s in await sessions(db)
        if s.get("card") and not s.get("over") and await _last_sign(db, s) <= cut
    ]
    if not found:
        return []
    for s in found:
        await drop(db, s["agent"])
    out = []
    for s in found:
        if await db.fetchone(
            "SELECT 1 FROM tasks WHERE message_id=? AND state='working' AND assignee_id=?",
            (s["card"], s["agent"]),
        ):
            out.append((s["card"], s["agent"]))
    return out


_COMMIT = re.compile(r"^[0-9a-f]{7,40}$")


async def sweep(db: Database, notifier: Any, now: datetime) -> list[str]:
    """A card started in a session that fell silent goes back to waiting, so a lost machine costs one card at most."""
    from hub.teams import derive  # lazy: it sits above the delivery modules that load this one

    done: list[str] = []
    for card, agent in await silent_cards(db, now):
        note = (
            f"back to waiting: its cloud session ({agent}) has been silent for {SILENT_S // 3600} h"
        )
        async with db.write() as c:
            cur = await c.execute(
                "UPDATE tasks SET state='submitted', claimed_at=NULL, updated_at=? WHERE message_id=? AND state='working'"
                " AND assignee_id=?",
                (stamp(), card, agent),
            )
            if cur.rowcount != 1:
                continue
            await audit(
                c,
                "system",
                "task.stage",
                card,
                {"from": "working", "to": "submitted", "note": note, "by": "cloud"},
            )
            posted = await dtasks._record_update(c, card, "system", "submitted", note, None)  # noqa: SLF001
        await dtasks._announce(db, notifier, "system", posted)  # noqa: SLF001
        await derive.rollup(db, None, card)  # a parent card follows its children
        done.append(card)
    return done


async def start_card(db: Database, dispatcher: Any, card: str, commit: str, now: datetime) -> str:
    async with starting:
        return await _start_card(db, dispatcher, card, commit, now)


async def _start_card(db: Database, dispatcher: Any, card: str, commit: str, now: datetime) -> str:
    """A cloud session for ONE card at a named commit. The text holds the two ids only (ADR 0008): the session reads the card
    from the hub and puts its result on it. "" = started; else why not, as a short code."""
    if not await enabled(db):
        return "cloud_off"
    if not _COMMIT.fullmatch(commit):
        return "bad_commit"
    t = await db.fetchone("SELECT assignee_id, state FROM tasks WHERE message_id=?", (card,))
    if t is None or t["state"] not in ("submitted", "working") or not t["assignee_id"]:
        return "card_not_open"
    if why := await may_start(db, now):
        return why
    if any(s.get("card") == card for s in await live(db, now)):
        return "already_started"
    sent = await dispatcher.fire_cloud(t["assignee_id"], f"card {card} at commit {commit}")
    if not sent.ok:
        return sent.error or "failed"
    await record_start(db, t["assignee_id"], sent.body, now, card)
    return ""
