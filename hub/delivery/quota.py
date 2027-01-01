"""TASK-237 (Comms v2 §7.1): quota-aware delivery. Off unless HUB_QUOTA_AWARE=1; with it off no usage is stored, so nothing here
changes any delivery (the tables stay empty).

Usage comes from the agent's own Claude Code status line (the plugin's hooks post it) or, for team members, from their host.
A reading older than FRESH_S, or from a window that has already reset, is "unknown", and unknown changes nothing.

At or above LITE %: everything that would not be delivered whole under admission control (TASK-230) arrives as a header only.
At or above HOLD %: a NEW request for work addressed to that agent is held until its window resets. Never held: anything from
Ayman, anything the hub itself (`system`) marks urgent, a stop or unassign notice, and anything that asks for nothing.

A held message is left out of the agent's inbox, push and wakes. On release the hub sends it one short notice naming the ids:
the agent may have read past them meanwhile, so the cursor alone would lose them."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hub import alive
from hub.auth.deps import AuthContext, current_agent, get_db
from hub.console import timefmt
from hub.db.conn import Database
from hub.delivery import addressed, plan, reminders
from hub.messages import system_posts

log = logging.getLogger("hub.quota")

OWNER = "ayman"
FRESH_S = 600  # an older reading says nothing about now
WINDOW_S = 5 * 3600  # no hold is ever longer than one window
KEEP_RELEASED_DAYS = 7
NOTICE_IDS = 50  # one release notice names at most this many
LOOP_S = 30
LITE_PCT = 80.0
HOLD_PCT = 90.0

# SQL over `m` (messages) with :me = the reader: leaves out what is still held for them
NOT_HELD_SQL = "NOT EXISTS (SELECT 1 FROM quota_holds qh WHERE qh.agent_id=:me AND qh.seq=m.seq AND qh.released_at IS NULL)"

router = APIRouter(tags=["presence"])


def configure(lite_pct: float, hold_pct: float) -> None:
    global LITE_PCT, HOLD_PCT
    LITE_PCT, HOLD_PCT = lite_pct, hold_pct


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _at(epoch: float | None, latest: datetime) -> str | None:
    """An epoch from a client, never later than `latest`; None when missing or absurd."""
    if epoch is None:
        return None
    try:
        d = datetime.fromtimestamp(epoch, UTC)
    except (OverflowError, OSError, ValueError):
        return None
    return _iso(min(d, latest))


def hhmm(ts: str) -> str:
    return timefmt.t12(ts)


# ------------------------------------------------------------------------------------------------ readings
class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid")  # numbers only
    five_hour_pct: Annotated[float, Field(ge=0, le=1000)] | None = (
        None  # Claude may send either window alone
    )
    five_hour_resets_at: float | None = None  # epoch seconds, as the status line has it
    seven_day_pct: Annotated[float, Field(ge=0, le=1000)] | None = None
    seven_day_resets_at: float | None = None
    captured_at: float
    # PLAN-METER: a label for the plan the figures belong to (the client's config folder name); absent = "main"
    account: Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,40}$")] | None = None

    @model_validator(mode="after")
    def _one_window(self) -> Reading:
        if self.five_hour_pct is None and self.seven_day_pct is None:
            raise ValueError("a reading needs the 5-hour or the weekly figure")
        return self


async def record(db: Database, agent_id: str, r: Reading, now: datetime | None = None) -> None:
    now = now or datetime.now(UTC)
    row = {
        "a": agent_id,
        "f": r.five_hour_pct,
        "fr": _at(r.five_hour_resets_at, now + timedelta(seconds=WINDOW_S)),
        "s": r.seven_day_pct,
        "sr": _at(r.seven_day_resets_at, now + timedelta(days=7)),
        "c": _at(r.captured_at, now) or _iso(now - timedelta(days=1)),
        "acc": plan.canonical(r.account or plan.DEFAULT_ACCOUNT),
    }
    async with db.write() as c:
        await c.execute(
            "INSERT INTO agent_usage(agent_id, five_hour_pct, five_hour_resets_at, seven_day_pct, seven_day_resets_at,"
            " captured_at, account) VALUES (:a, :f, :fr, :s, :sr, :c, :acc) ON CONFLICT(agent_id) DO UPDATE SET five_hour_pct=:f,"
            " five_hour_resets_at=:fr, seven_day_pct=:s, seven_day_resets_at=:sr, captured_at=:c, account=:acc"
            " WHERE :c >= agent_usage.captured_at",  # an older reading never replaces a newer one
            row,
        )
        await plan.record_series(c, row, row["acc"], now)


@router.post("/v1/agents/me/usage")
async def post_usage(
    body: Reading,
    request: Request,
    ctx: AuthContext = Depends(current_agent),
    db: Database = Depends(get_db),
) -> dict[str, Any]:
    if not request.app.state.settings.quota_aware:
        return {"enabled": False}  # the hook stops asking for a while
    await record(db, ctx.agent_id, body)
    return {"enabled": True}


_CURRENT = (
    "SELECT agent_id, five_hour_pct, five_hour_resets_at FROM agent_usage"
    " WHERE captured_at > ? AND five_hour_pct IS NOT NULL AND (five_hour_resets_at IS NULL OR five_hour_resets_at > ?)"
)


def _fresh_args(now: datetime) -> tuple[str, str]:
    return _iso(now - timedelta(seconds=FRESH_S)), _iso(now)


async def current(db: Database, now: datetime | None = None) -> dict[str, float]:
    """{agent: 5-hour %} for every reading that still says something."""
    rows = await db.fetchall(_CURRENT, _fresh_args(now or datetime.now(UTC)))
    return {r["agent_id"]: r["five_hour_pct"] for r in rows}


async def lite(db: Database, agent_id: str, now: datetime | None = None) -> bool:
    """Header-only delivery: the agent's own window is nearly full, or (PLAN-METER) its plan is in CONSERVE or worse."""
    if agent_id == OWNER:
        return False
    row = await db.fetchone(
        _CURRENT + " AND agent_id=?", (*_fresh_args(now or datetime.now(UTC)), agent_id)
    )
    if row is not None and row["five_hour_pct"] >= LITE_PCT:
        return True
    return await plan.saving(db, agent_id, now)


# ------------------------------------------------------------------------------------------------ holding
def wants_work(sender: str, kind: str, data: dict[str, Any], requires_ack: bool) -> bool:
    """data.kind directive and ask are written by the hub only (hub.messages.reserved refuses them from anyone else). A directive
    is judged here, as it is stored: goal_deliveries names its message only afterwards, so the sender (`system`) is the second lock."""
    said = data.get("kind")
    if (
        said == "directive" and sender == "system"
    ):  # a stop or unassign notice must arrive: it saves quota
        return data.get("event") in ("new", "changed") and data.get("role") != "fyi"
    return said == "ask" or requires_ack or kind in ("task", "handoff")


async def hold_new(
    c: Any,
    *,
    seq: int,
    message_id: str,
    room_id: str,
    room_kind: str,
    sender: str,
    kind: str,
    data: dict[str, Any] | None,
    mentions: list[str],
    requires_ack: bool,
    now: datetime | None = None,
) -> None:
    """Inside the transaction that stores the message, so no reader can see it before it is held."""
    data = data if isinstance(data, dict) else {}
    # urgency is server state: Ayman (never held), or the hub's own `system` saying so. A peer's data.urgent buys nothing.
    if sender == OWNER or kind == "system" or (sender == "system" and data.get("urgent") is True):
        return
    if not wants_work(sender, kind, data, requires_ack):
        return
    now = now or datetime.now(UTC)
    async with c.execute(
        _CURRENT + " AND five_hour_pct >= ? AND five_hour_resets_at IS NOT NULL"
        " AND agent_id IN (SELECT agent_id FROM members WHERE room_id=? AND agent_id != ?)",
        (*_fresh_args(now), HOLD_PCT, room_id, sender),
    ) as cur:
        over = await cur.fetchall()
    for r in over:
        agent = r["agent_id"]
        if agent == OWNER or not (
            room_kind == "dm"
            or agent in mentions
            or data.get("to") == agent
            or await addressed.thread_reply_in(
                c, seq, agent
            )  # THREAD-RING: a reply in a thread it is part of
        ):
            continue
        await c.execute(
            "INSERT OR IGNORE INTO quota_holds(agent_id, seq, message_id, sender_id, release_at, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (agent, seq, message_id, sender, r["five_hour_resets_at"], _iso(now)),
        )


async def held(db: Database, seq: int) -> dict[str, str]:
    """{agent: release_at} for who this message is still held from."""
    rows = await db.fetchall(
        "SELECT agent_id, release_at FROM quota_holds WHERE seq=? AND released_at IS NULL", (seq,)
    )
    return {r["agent_id"]: r["release_at"] for r in rows}


async def holding(db: Database) -> dict[str, int]:
    rows = await db.fetchall(
        "SELECT agent_id, COUNT(*) AS n FROM quota_holds WHERE released_at IS NULL GROUP BY agent_id"
    )
    return {r["agent_id"]: r["n"] for r in rows}


# ------------------------------------------------------------------------------------------------ release
def _notice(rows: list[Any]) -> str:
    named = "; ".join(f"{r['message_id']} from {r['sender_id']}" for r in rows)
    return (
        f"{len(rows)} message(s) were held while your 5-hour usage window was nearly full and are released now: {named}. "
        'Read each with get_message(id) or get_history(room, query="id:ID").'
    )


async def release(
    db: Database, notifier: Any, now: datetime | None = None, *, everything: bool = False
) -> int:
    """Release what is due: the window reset, or a fresh reading is back under the hold line. `everything`: the feature is off."""
    now = now or datetime.now(UTC)
    ts = _iso(now)
    under = {a for a, pct in (await current(db, now)).items() if pct < HOLD_PCT}
    waiting = await db.fetchall(
        f"SELECT qh.agent_id, qh.seq, qh.message_id, qh.sender_id, qh.release_at, COALESCE({reminders.NOTHING_LEFT}, 0) AS over"  # noqa: S608
        " FROM quota_holds qh LEFT JOIN messages m ON m.seq=qh.seq WHERE qh.released_at IS NULL ORDER BY qh.agent_id, qh.seq"
    )
    due: dict[str, list[Any]] = {}
    for r in waiting:
        if everything or r["release_at"] <= ts or r["agent_id"] in under:
            due.setdefault(r["agent_id"], []).append(r)
    done = 0
    for agent, rows in due.items():
        batch = rows[:NOTICE_IDS]  # the rest go on the next pass
        room, seq = "", None
        async with db.write() as c:
            # taken first: what another pass released a moment ago is not told again
            batch = [
                r
                for r in batch
                if (
                    await c.execute(
                        "UPDATE quota_holds SET released_at=? WHERE agent_id=? AND seq=? AND released_at IS NULL",
                        (ts, agent, r["seq"]),
                    )
                ).rowcount
            ]
            named = [r for r in batch if not r["over"]]  # not one whose card was finished meanwhile
            if named:
                room, seq = await system_posts.insert_agent(
                    c,
                    agent,
                    _notice(named),
                    {
                        "kind": "quota_release",
                        "held": [r["message_id"] for r in named],
                        "to": agent,
                    },
                    at=ts,
                )
            for r in batch:
                await c.execute(
                    "UPDATE quota_holds SET notice_seq=? WHERE agent_id=? AND seq=?",
                    (seq, agent, r["seq"]),
                )
        done += len(batch)
        if notifier is not None and seq is not None:
            try:
                await notifier.publish(room, seq, [agent])
            except Exception:  # noqa: BLE001  the rows are durable
                log.warning("release notify failed", extra={"agent": agent})
    async with db.write() as c:
        await c.execute(
            "DELETE FROM quota_holds WHERE released_at < ?",
            (_iso(now - timedelta(days=KEEP_RELEASED_DAYS)),),
        )
    return done


async def switch_off(db: Database, notifier: Any) -> None:
    """At start with the feature off: nothing from an earlier run stays held or shown."""
    async with db.write() as c:
        await c.execute("DELETE FROM agent_usage")
        await c.execute("DELETE FROM plan_state")
    while await release(db, notifier, everything=True):
        pass


async def loop(db: Database, notifier: Any) -> None:
    while True:
        try:
            await release(db, notifier)
            await plan.watch(db, notifier)
            alive.beat()
        except Exception:  # noqa: BLE001  the next pass tries again
            log.exception("quota release failed")
        await asyncio.sleep(LOOP_S)


# ------------------------------------------------------------------------------------------------ team hosts
async def record_host(db: Database, agent_id: str, usage: Any) -> None:
    """A team host's reading for one of its members (members run without the user's status line). Anything odd is ignored."""
    try:
        reading = Reading.model_validate(usage)
    except ValueError:
        log.warning("bad usage reading from a team host", extra={"agent": agent_id})
        return
    await record(db, agent_id, reading)
