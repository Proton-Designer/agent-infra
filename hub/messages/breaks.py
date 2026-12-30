"""PAIR-LIMIT-PROGRESS (Ayman, 2026-12-29): no loop limit ever waits for a person.

A chain that a loop limit stops takes a BREAK and reopens by itself: 15 min, then 30, 60, and 4 h each time, with 10 messages
after each. Progress (hub/messages/progress.py) or a person's message clears the steps and ends a running break. Over the 24 h
ceiling only time or a person does: the ceiling holds whatever the progress. Whoever was refused is rung once when it ends.
Ayman is not asked and not pushed; the daily digest has one line about chains that got as far as the 4 h step."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from hub.auth.tokens import in_seconds
from hub.console import timefmt
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import now
from hub.messages import progress

log = logging.getLogger("hub.messages.breaks")

STEPS_S = (900, 1800, 3600, 14400)
ALLOWANCE = 10  # messages after a break, before the next one
FORGET_S = 86400  # a chain quiet this long after its break starts from nothing


@dataclass(frozen=True)
class Rec:
    kind: str  # pair | hop | tasks
    step: int  # breaks in a row; 0 = progress cleared them (hop and tasks: the count starts again at `base`)
    base: str  # messages newer than this count
    until: str = ""  # the break's end
    stopped_at: str = ""  # its start


@dataclass(frozen=True)
class Stop:
    key: str
    room_id: str
    agents: str  # "a,b"
    chain: str | None
    rec: Rec
    new: bool  # this send started the break
    said: str
    wait_s: int


def _at(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _iso(at: datetime) -> str:
    return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def decide(
    at: str,
    rec: Rec | None,
    times: list[str],  # of the chain's messages since the last person
    *,
    trigger: str | None,  # the limit the chain is over now: pair | hop | tasks | None
    fresh: int,  # that limit's own size: the allowance right after progress
    progress_at: str | None,
    person_at: str | None,
    ceiling: bool,  # over the 24 h ceiling
    window_s: int,
) -> tuple[bool, Rec | None, bool]:
    """(may it be sent, the record to keep, did a break start now). No state of its own: the worst case is proved by running it."""
    if rec:
        mark = rec.stopped_at or rec.base
        if person_at and person_at > mark:
            rec = None
        elif not ceiling and progress_at and progress_at > mark:
            rec = None if rec.kind == "pair" else Rec(rec.kind, 0, progress_at)
        elif _at(at) - _at(max(rec.until, rec.base)) > timedelta(seconds=FORGET_S):
            rec = None
    if rec is None:
        if trigger is None:
            return True, None, False
        if trigger != "pair" and progress_at:  # the depth stays; the count starts at the progress
            rec = Rec(trigger, 0, progress_at)
        else:
            return False, _break(at, trigger, 1), True
    if rec.until and at < rec.until:
        return False, rec, False
    base = rec.base
    if rec.kind == "pair" and not ceiling:  # "quickly": only the window counts
        base = max(base, _iso(_at(at) - timedelta(seconds=window_s)))
    if sum(t > base for t in times) < (ALLOWANCE if rec.step else fresh):
        return True, rec, False
    return False, _break(at, rec.kind, rec.step + 1), True


def _break(at: str, kind: str, step: int) -> Rec:
    until = _iso(_at(at) + timedelta(seconds=STEPS_S[min(step, len(STEPS_S)) - 1]))
    return Rec(kind, step, until, until, at)


def _rec(row: Any) -> Rec:
    return Rec(row["kind"], row["step"], row["base"], row["until"], row["stopped_at"])


async def _running(c: Any, room: Any, sender: str, mentions: list[str], at: str) -> Any:
    """A break of the sender's still running in this room with whom it now writes to: a new chain does not get round it."""
    async with c.execute(
        "SELECT * FROM loop_breaks WHERE room_id=? AND until > ? AND instr(',' || agents || ',', ',' || ? || ',')",
        (room["id"], at, sender),
    ) as cur:
        for row in await cur.fetchall():
            if room["kind"] == "dm" or set(mentions) & set(row["agents"].split(",")):
                return row
    return None


async def gate(
    c: Any,
    *,
    room: Any,
    sender: str,
    chain: str | None,
    mentions: list[str],
    at: str,
    person_spoke: Callable[
        [Any, str], Awaitable[int]
    ],  # seq of the last message of a person in the room
    over: str | None,  # hop | tasks: the depth limit this message is over
    hop: int,
    anchored: bool,  # work handed out or reported: a running chatter break does not hold it
    hop_limit: int,
) -> Stop | None:
    """Asked inside the write that stores the message, so two sends at once cannot both pass. None: send it (and what the
    record became is written here). A Stop: nothing is written; the caller refuses the send and then `save`s it."""
    running = None if anchored else await _running(c, room, sender, mentions, at)
    chain_of = running["chain_id"] if running else chain
    trigger, ceiling = over, False
    if running is None and (chain is None or not (over or hop)):
        return None
    spoke = await person_spoke(c, room["id"])
    async with c.execute(
        "SELECT sender_id, created_at, kind, caused_by FROM messages WHERE (chain_id=? OR id=?) AND +room_id=? AND +seq > ?"
        " AND card_event=0",
        (chain_of, chain_of, room["id"], spoke),
    ) as cur:
        rows = await cur.fetchall()
    who = {r["sender_id"] for r in rows} | {sender}
    if running:
        who = set(running["agents"].split(","))
    day_ago = _iso(_at(at) - timedelta(seconds=progress.DAY_S))
    if len(who) == 2:
        talk = [r for r in rows if not (r["kind"] == "task" and r["caused_by"] is not None)]
        ceiling = bool(
            progress.limits_cfg.PAIR_LIMIT
        ) and (  # the limit off: its ceiling is off too
            sum(r["created_at"] > day_ago for r in talk) >= progress.limits_cfg.PAIR_CEILING
        )
        if over is None:
            rows = talk
            if (
                not running
                and chain_of
                and (stop := await progress.paused(c, room["id"], chain_of, sender, at, spoke))
            ):
                trigger = "pair"
                ceiling = stop.ceiling
    key = running["key"] if running else _key(room["id"], who, chain_of)
    row = running
    if row is None:
        async with c.execute("SELECT * FROM loop_breaks WHERE key=?", (key,)) as cur:
            row = await cur.fetchone()
    if row is None and trigger is None:
        return None
    rec = _rec(row) if row else None
    mark = (
        (rec.stopped_at or rec.base)
        if rec
        else _iso(_at(at) - timedelta(seconds=progress.limits_cfg.PAIR_WINDOW_S))
    )
    progress_at = await progress.last(c, sorted(who), mark)
    person_at = None
    if spoke:
        async with c.execute("SELECT created_at FROM messages WHERE seq=?", (spoke,)) as cur:
            said = await cur.fetchone()
        person_at = said["created_at"] if said else None
    fresh = progress.limits_cfg.PAIR_LIMIT if (rec.kind if rec else trigger) != "hop" else hop_limit
    ok, new_rec, new = decide(
        at, rec, [r["created_at"] for r in rows], trigger=trigger, fresh=fresh, progress_at=progress_at,
        person_at=person_at, ceiling=ceiling, window_s=progress.limits_cfg.PAIR_WINDOW_S,
    )  # fmt: skip
    agents = ",".join(sorted(who))
    if ok:
        # the sender is writing now: no ring for them. Somebody else still waiting keeps the row until they are rung
        waiting = (
            set(filter(None, row["refused"].split(","))) - {sender}
            if row and not row["rung"]
            else set()
        )
        refused = ",".join(sorted(waiting))
        if new_rec is not None:
            await _write(
                c, key, room["id"], chain_of, agents, new_rec, refused, row["rung"] if row else 0
            )
        elif waiting and rec:
            await _write(c, key, room["id"], chain_of, agents, replace(rec, until=at), refused)
        else:
            await c.execute("DELETE FROM loop_breaks WHERE key=?", (key,))
        return None
    assert new_rec is not None
    wait = max(1, int((_at(new_rec.until) - _at(at)).total_seconds()) + 1)
    return Stop(
        key, room["id"], agents, chain_of, new_rec, new, _said(new_rec, wait, ceiling), wait
    )


def _key(room_id: str, who: set[str], chain: str | None) -> str:
    """Two agents are one line of work in a room however it is threaded; three or more are their chain."""
    return "|".join([room_id, *sorted(who)]) if len(who) == 2 else str(chain)


WHY = {
    "pair": "two agents went back and forth with nothing finished",
    "hop": "the chain reached the hop limit",
    "tasks": "tasks were handed back and forth",
}


def _said(rec: Rec, wait_s: int, ceiling: bool) -> str:
    why = (
        f"two agents reached {progress.limits_cfg.PAIR_CEILING} messages in 24 h"
        if ceiling
        else WHY[rec.kind]
    )
    sooner = (
        "Only a person's message ends this break sooner."
        if ceiling
        else "It ends at once when you finish something the hub can see (a commit, a review verdict, a card to review or"
        " complete, a deploy) or a person writes. Otherwise do the work and write ONE message with the result."
    )
    return f"NOT SENT: {why}. A break, not a stop: write again at {rec.until} (in {wait_s} s); you will be rung then. {sooner}"


async def _write(
    c: Any,
    key: str,
    room_id: str,
    chain: str | None,
    agents: str,
    rec: Rec,
    refused: str,
    rung: int = 0,
) -> None:
    await c.execute(
        "INSERT OR REPLACE INTO loop_breaks(key, room_id, chain_id, agents, kind, step, base, until, stopped_at, refused, rung)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (
            key,
            room_id,
            chain,
            agents,
            rec.kind,
            rec.step,
            rec.base,
            rec.until,
            rec.stopped_at,
            refused,
            rung,
        ),
    )


async def save(db: Database, stop: Stop, sender: str, action: str) -> None:
    """After a refusal (its own write: the send's rolled back). Every refused send is audited as `action`."""
    async with db.write() as c:
        await audit(c, sender, action, stop.room_id, {"chain": stop.chain}, ok=False)
        async with c.execute(
            "SELECT step, until, refused FROM loop_breaks WHERE key=?", (stop.key,)
        ) as cur:
            row = await cur.fetchone()
        same = row is not None and row["step"] == stop.rec.step and row["until"] >= now()
        refused = set(filter(None, row["refused"].split(","))) if same and row else set()
        refused.add(sender)
        await _write(
            c, stop.key, stop.room_id, stop.chain, stop.agents, stop.rec, ",".join(sorted(refused))
        )
        if stop.new and not same:
            await audit(
                c, sender, "limit.break", stop.room_id,
                {"key": stop.key, "agents": stop.agents, "kind": stop.rec.kind, "step": stop.rec.step, "until": stop.rec.until},
                ok=False,
            )  # fmt: skip


async def _forget(db: Database) -> None:
    """A break long over, with nobody left to ring, is no longer read by anything."""
    async with db.write() as c:
        await c.execute(
            "DELETE FROM loop_breaks WHERE (rung=1 OR refused='') AND MAX(until, base) < ?",
            (in_seconds(-2 * FORGET_S),),
        )


async def ring_due(db: Database, state: Any) -> list[str]:
    """Ring, once, whoever was refused in a break that is over: its time is up, or progress or a person ended it."""
    from hub.auth import scopes as sc
    from hub.auth.deps import AuthContext
    from hub.limits import get_limits
    from hub.messages import service as messages

    hub = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")
    rung: list[str] = []
    if await get_limits(state).is_paused(db):
        return rung  # the global pause is Ayman's switch: nobody is rung while it is on, and no ring is used up
    await _forget(db)
    for row in await db.fetchall("SELECT * FROM loop_breaks WHERE rung=0 AND refused != ''"):
        at = now()
        async with db.write() as c:
            if row["until"] > at:  # still running: did something end it?
                who = row["agents"].split(",")
                ended = await progress.last(c, who, row["stopped_at"])
                if not ended:
                    async with c.execute(
                        "SELECT 1 FROM messages m JOIN agents a ON a.id=m.sender_id WHERE m.room_id=? AND m.created_at > ?"
                        " AND a.kind != 'system' AND (a.kind='human' OR a.trust_tier='owner')",
                        (row["room_id"], row["stopped_at"]),
                    ) as cur:
                        ended = await cur.fetchone()
                if not ended:
                    continue
            async with c.execute(
                "UPDATE loop_breaks SET rung=1, until=MIN(until, ?) WHERE key=? AND rung=0 AND stopped_at=? RETURNING refused",
                (at, row["key"], row["stopped_at"]),
            ) as cur:
                claimed = await cur.fetchone()
            if claimed is None:
                continue
        for agent in filter(None, claimed["refused"].split(",")):
            other = ", ".join(a for a in row["agents"].split(",") if a != agent)
            try:
                sent = await messages.send_dm(
                    db, hub, agent,
                    f"Your break with {other} is over. What you tried to send at {timefmt.at12(row['stopped_at'])} was not sent:"
                    " send it now if it still matters, as one message.",
                    data={"break_over": row["room_id"]}, mentions=[agent], limits=get_limits(state),
                )  # fmt: skip
                await messages.notify_committed(state, db, sent, hub.agent_id)
                rung.append(agent)
            except (
                Exception
            ):  # a revoked agent, a paused hub: one failed ring must not stop the others
                log.exception("break-over ring failed for %s", agent)
    return rung


async def digest_line(db: Database, since: str) -> str:
    """One line, only for chains that got as far as the 4 h step."""
    breaks: dict[str, list[dict[str, Any]]] = {}
    parts = []
    async with db.write() as c:
        async with c.execute(
            "SELECT detail FROM audit_log WHERE at > ? AND action='limit.break'", (since,)
        ) as cur:
            for r in await cur.fetchall():
                d = json.loads(r["detail"])
                breaks.setdefault(d["agents"], []).append(d)
        for agents, got in sorted(breaks.items()):
            if max(d["step"] for d in got) >= len(STEPS_S):
                moved = await progress.last(c, agents.split(","), since)
                parts.append(
                    f"{agents.replace(',', ' + ')}: {len(got)} breaks, {'some' if moved else 'no'} progress"
                )
    return f"Long loop breaks: {'; '.join(parts)}." if parts else ""


async def loop(db: Database, state: Any, every_s: float = 30.0) -> None:
    import asyncio

    from hub import alive

    while True:
        await asyncio.sleep(every_s)
        try:
            await ring_due(db, state)
            alive.beat()  # one agent who cannot be rung is no failed pass (ring_due logs it and goes on)
        except Exception:
            log.exception("break sweep failed")
