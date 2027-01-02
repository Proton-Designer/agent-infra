"""TASK-234: the wake ladder. A message that is FOR an agent (a DM, an @mention, Ayman's own words, a directive) and still unread
climbs one rung after each timeout, using only what already exists:

  1  the push at send time (hub_channel, wake dispatcher): already happened when the item is opened
  2  the hook drain at the agent's next turn (TASK-228 peek, client side): recorded here, nothing to send
  3  a tmux doorbell by the team host, for ANY idle team member (the lead included: the host's pane check is the safety, since
     Ayman's own typing is real text in the box), only on evidence of an idle input box. The host REPORTS each request's
     outcome (rung | skipped:<reason> | no_pane); a skip is retried with backoff (BACKOFF_S) and never advances the item;
     after the last retry the item is marked undeliverable(reason), shown to the sender and on System and Home
  4  a dead session: the supervisor's own restore path (it already runs): recorded
  5  a card on Ayman's Home

Pull-only cloud kinds skip to rung 5 after a longer wait. Reading or replying ends it. No wake carries message content (ADR 0008).
Off unless HUB_WAKE_LADDER=1: then nothing here runs."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import alive
from hub.agents.service import ON_DEMAND_KINDS
from hub.db.conn import Database, ReadStalled
from hub.delivery import admission, channel_state, received, reminders, ring_retry
from hub.delivery.addressed import cc_sql
from hub.limits.manager import Limits
from hub.messages import reserved
from hub.rules import service as rules

log = logging.getLogger("hub.ladder")
# seconds between the rung just taken and the next one
TIMEOUTS = {1: 30, 2: 120, 3: 300, 4: 600}
CLOUD_TTL_S = 4 * 3600
LAST_RUNG = 5
FAST_REPORT_S = 120  # WAKE-IDLE-FAST: the host's last look at the member's pane is this recent, or it is not "known idle"
DOORBELL_STALE_S = 120  # a request the host did not collect in time is dropped
DOORBELL_GAP_S = 300  # at most one doorbell per agent in this window
QUIET_RETRY_S = 60  # a doorbell held by the agent's rules is tried again
BACKOFF_S = (
    30,
    60,
    120,
    300,
)  # DELIVERY-LOOP C: waits before the retries of a skipped doorbell; then undeliverable
NOT_READY_S = 15  # a request dropped because the member was not ready is asked for again this soon
MAX_RINGS = 3  # typed doorbells with no read before the message is called undeliverable
RING_RESULT = re.compile(r"^(rung|no_pane|skipped:[a-z0-9_]{1,40})$")
CURSOR_KEY = "ladder_cursor"


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


# "is a directive" comes from the hub's own delivery record, never from `data`, which the sender writes
_DIRECTIVE = reserved.directive_sql("mem.agent_id")
LINK_S = 5  # a directive is sent first and recorded as delivered right after: do not move past it in between
_LINKING = (
    "SELECT MIN(m.seq) AS seq FROM messages m WHERE m.seq > ? AND m.sender_id='system' AND m.created_at > ?"
    " AND EXISTS (SELECT 1 FROM goal_deliveries gd JOIN members mem ON mem.agent_id=gd.agent_id AND mem.room_id=m.room_id"
    " WHERE gd.message_id IS NULL AND gd.superseded=0)"
)
# "For me" is the same rule that decides what is delivered whole (TASK-230 admission, directives included), read per recipient:
# what admission would send as a header only, or not at all, never climbs.
# ROOM-ADDRESSING: whatever else makes it mine (Ayman's post, a reply to me), a copy for my information never climbs
_FOR_ME = f"({admission.FULL_SQL} AND NOT {cc_sql(':me')})".replace(":me", "mem.agent_id")
# NIGHT-20: the four notes of the hub that ask their reader to act on a card. `data` counts only because the sender is the hub.
_HUB_ASKS = (
    "(m.sender_id='system' AND m.kind='text' AND COALESCE(json_extract(m.data,'$.kind'),'') IN"
    " ('task_sent_back','task_review','task_reassigned','task_unblocked'))"
)


def _turn(me: str) -> str:
    """Over such a note `m`: is it still `me`'s turn on that card? Not when it is finished or blocked, was handed on, or the verdict
    is in; and never for who lost it ("No longer yours" is the same kind as "Yours now")."""
    asked = (
        "t.state='review' AND EXISTS (SELECT 1 FROM both_card_reviews v WHERE v.task_id=t.message_id AND v.sha=''"
        f" AND v.verdict IS NULL AND v.reviewer_id={me})"
    )
    holds = f"t.assignee_id={me}"
    return (
        "EXISTS (SELECT 1 FROM tasks t WHERE t.message_id=json_extract(m.data,'$.task_id') AND CASE json_extract(m.data,'$.kind')"
        f" WHEN 'task_review' THEN {asked}"
        f" WHEN 'task_sent_back' THEN t.state='working' AND {holds}"
        f" WHEN 'task_reassigned' THEN t.state IN ('submitted','working') AND {holds}"
        f" ELSE ({asked}) OR (t.state IN ('submitted','working') AND {holds}) END)"
    )


async def _enrol(db: Database, c: Any, at: datetime) -> None:
    """Open an item for every new message that is FOR someone. The first run starts at the newest message: no backlog storm."""
    async with c.execute("SELECT value FROM hub_state WHERE key=?", (CURSOR_KEY,)) as cur:
        row = await cur.fetchone()
    async with c.execute("SELECT COALESCE(MAX(seq), 0) AS top FROM messages") as cur:
        top = (await cur.fetchone())["top"]
    since = int(row["value"]) if row else top
    async with c.execute(_LINKING, (since, _iso(at - timedelta(seconds=LINK_S)))) as cur:
        linking = (await cur.fetchone())["seq"]
    if linking is not None:
        top = linking - 1
    if row is None or top > since:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (CURSOR_KEY, str(top), _iso(at)),
        )
    if top <= since:
        return
    async with c.execute(
        "SELECT m.seq, m.sender_id, m.created_at, mem.agent_id, a.kind FROM messages m"
        " JOIN rooms r ON r.id=m.room_id JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id != m.sender_id"
        " JOIN agents a ON a.id=mem.agent_id AND a.revoked_at IS NULL AND a.kind NOT IN ('human','system')"
        " WHERE m.seq > ? AND m.seq <= ? AND "
        + _FOR_ME
        # task updates and status lines are not asks; the hub's own notices are not either, except a directive it delivers
        # and a note that says it is the reader's turn on a card
        + " AND ("
        + _DIRECTIVE
        + f" OR ({_HUB_ASKS} AND {_turn('mem.agent_id')})"
        + " OR (m.sender_id != 'system' AND m.kind IN ('text','task','handoff')))",
        (since, top),
    ) as cur:
        found = await cur.fetchall()
    for r in found:
        cloud = r["kind"] in ON_DEMAND_KINDS
        wait = CLOUD_TTL_S if cloud else TIMEOUTS[1]
        await c.execute(
            "INSERT OR IGNORE INTO ladder_items(seq, agent_id, sender_id, created_at, rung, fired, due_at) VALUES (?,?,?,?,?,?,?)",
            (
                r["seq"],
                r["agent_id"],
                r["sender_id"],
                r["created_at"],
                LAST_RUNG - 1 if cloud else 1,  # a pull-only app has no rung but the last
                "",  # CHANNEL-PLUGIN: rung 1 (the push) is stamped only on proof that it reached the session (channel_state.settle_shown)
                _iso(_parse(r["created_at"]) + timedelta(seconds=wait)),
            ),
        )


# received (hub/delivery/received.py), or any later post in the room: that says as much here, where the next rung only rings again.
# Either ends the ladder, as does the agent going away, and a message whose card needs nothing any more.
_OVER = (
    "EXISTS (SELECT 1 FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=ladder_items.agent_id"
    f" WHERE m.seq=ladder_items.seq AND ({received.received_sql('ladder_items.agent_id')}"
    " OR EXISTS (SELECT 1 FROM messages x WHERE x.room_id=m.room_id"
    " AND x.seq > m.seq AND x.sender_id=ladder_items.agent_id)))"
    " OR NOT EXISTS (SELECT 1 FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=ladder_items.agent_id"
    " JOIN agents a ON a.id=mem.agent_id AND a.revoked_at IS NULL WHERE m.seq=ladder_items.seq)"
    f" OR EXISTS (SELECT 1 FROM messages m WHERE m.seq=ladder_items.seq AND ({reminders.NOTHING_LEFT}"
    f" OR ({_HUB_ASKS} AND NOT {_turn('ladder_items.agent_id')})))"
)


async def may_ring(db: Any, agent_id: str) -> bool:
    """Evidence that typing into this member's pane is harmless, as far as the hub can know (the host looks at the pane too):
    it is in a running team, and is idle, never waiting on a prompt. The lead is a member like any other: what protects Ayman's
    typing in its pane is the host's pane check (real typed text = no ring, reported as skipped:input_not_empty and retried)."""
    member = await db.fetchone(
        "SELECT t.id, s.state, s.reported_at FROM team_members m JOIN teams t ON t.id=m.team_id AND t.status='running'"
        " LEFT JOIN team_member_state s ON s.team_id=t.id AND s.agent_id=m.agent_id"
        " WHERE m.agent_id=? AND m.removed_at IS NULL",
        (agent_id,),
    )
    if member is None:
        return False
    beacon = await db.fetchone("SELECT state FROM agent_beacons WHERE agent_id=?", (agent_id,))
    if beacon is not None:
        return beacon["state"] == "idle"
    return member["state"] == "idle"


async def known_idle_no_channel(db: Any, agent_id: str, at: datetime) -> bool:
    """WAKE-IDLE-FAST: a team member that is idle (hook beacon or the host's pane reading, both fresh enough to trust) and has no
    live push channel (team sessions run without channels): rungs 1 and 2 cannot reach it (the push goes nowhere, the hook drain
    waits for a next turn that never starts), so the doorbell is the only thing that can, and waiting 150 s for it was the delay
    Ayman saw. Busy members and members with a live channel keep the ladder as it is."""
    if not await may_ring(db, agent_id):
        return False
    row = await db.fetchone(
        "SELECT s.reported_at, p.connected, p.connection_kind FROM team_members m"
        " LEFT JOIN team_member_state s ON s.team_id=m.team_id AND s.agent_id=m.agent_id"
        " LEFT JOIN presence p ON p.agent_id=m.agent_id WHERE m.agent_id=? AND m.removed_at IS NULL",
        (agent_id,),
    )
    if row is None or (row["connected"] and row["connection_kind"] == "channel"):
        return False
    try:
        seen = _parse(row["reported_at"])
    except (TypeError, ValueError):
        return False
    return (at - seen).total_seconds() <= FAST_REPORT_S


async def _fast_track(db: Database, at: datetime) -> None:
    """Items of known-idle channel-less members skip the two waits that cannot help: they go to rung 2 now, so the next step is the
    doorbell (still held by may_ring, the gap and the host's own pane check)."""
    rows = await db.fetchall(
        "SELECT DISTINCT agent_id FROM ladder_items WHERE done_at IS NULL AND rung=1 AND due_at > ?",
        (_iso(at),),
    )
    for r in rows:
        if not await known_idle_no_channel(db, r["agent_id"], at):
            continue
        window = await ring_retry.window(db, r["agent_id"])
        items = await db.fetchall(
            "SELECT seq, created_at FROM ladder_items WHERE agent_id=? AND done_at IS NULL AND rung=1 AND due_at > ?",
            (r["agent_id"], _iso(at)),
        )
        for item in items:
            due = at
            if (
                window
                and at.timestamp() < window[1]
                and _parse(item["created_at"]).timestamp() > window[0]
                and not await ring_retry.rings_at_once(db, item["seq"], r["agent_id"])
            ):  # ROOM-RING-BUNDLE: collected by the wake dispatcher: the doorbell waits for the window's end too
                due = datetime.fromtimestamp(window[1], UTC)
            async with db.write() as c:
                await c.execute(
                    "UPDATE ladder_items SET rung=2, fired='1,2', due_at=? WHERE seq=? AND agent_id=? AND done_at IS NULL AND rung=1",
                    (_iso(due), item["seq"], r["agent_id"]),
                )


async def _doorbell_free_at(db: Any, agent_id: str, at: datetime) -> str | None:
    """When the next doorbell may be asked for, or None if now. None also while one is still waiting to be collected."""
    row = await db.fetchone(
        "SELECT sent_at FROM ladder_doorbells WHERE agent_id=? AND sent_at > ?",
        (agent_id, _iso(at - timedelta(seconds=DOORBELL_GAP_S))),
    )
    return None if row is None else _iso(_parse(row["sent_at"]) + timedelta(seconds=DOORBELL_GAP_S))


async def _new_messages(db: Database) -> bool:
    """`_enrol` has something to do: a message past its cursor, or no cursor yet."""
    row = await db.fetchone(
        "SELECT (SELECT CAST(value AS INTEGER) FROM hub_state WHERE key=?) AS at, (SELECT COALESCE(MAX(seq), 0) FROM messages) AS top",
        (CURSOR_KEY,),
    )
    return row is None or row["at"] is None or row["top"] > row["at"]


async def sweep(db: Database, at: datetime | None = None) -> list[tuple[int, str, int]]:
    """One pass. Returns the rungs taken now as (seq, agent, rung)."""
    at = at or datetime.now(UTC)
    if await Limits.is_paused(db):
        return []  # a paused hub wakes nobody
    taken: list[tuple[int, str, int]] = []
    # This runs every two seconds and every other read of the hub waits for an open write: look first, write only what changes.
    if await _new_messages(db):
        async with db.write() as c:
            await _enrol(db, c, at)
    await _fast_track(db, at)
    live = _iso(at - timedelta(seconds=LIVE_S))
    if await db.fetchone(
        f"SELECT 1 FROM ladder_items WHERE done_at IS NULL AND ({_OVER} OR (rung >= {LAST_RUNG} AND {_PUSHED})) LIMIT 1",
        (live,),
    ):
        async with db.write() as c:
            # CHANNEL-PLUGIN: shown in the session (transcript proof) = the push at rung 1 arrived: said first, it stamps the rung
            await channel_state.settle_shown(c, at)
            await c.execute(
                f"UPDATE ladder_items SET done_at=?, due_at=NULL WHERE done_at IS NULL AND ({_OVER})",
                (_iso(at),),
            )
            # pushed to a live daemon and out of rungs: settled for good, so a later restart of that daemon (a deploy) neither
            # shows it again nor rings
            await c.execute(
                f"UPDATE ladder_items SET done_at=?, due_at=NULL WHERE done_at IS NULL AND rung >= {LAST_RUNG} AND {_PUSHED}",
                (_iso(at), live),
            )
    due = await db.fetchall(
        "SELECT seq, agent_id, rung, fired FROM ladder_items WHERE done_at IS NULL AND due_at <= ?"
        # RM-6: waits where it is until its host opens it; Ayman's own go up the ladder as ever
        " AND (agent_id NOT IN (SELECT agent_id FROM asleep) OR seq IN (SELECT seq FROM messages WHERE sender_id='ayman'))"
        " ORDER BY seq, agent_id",
        (_iso(at),),
    )
    for r in due:
        rung = r["rung"] + 1
        if rung > 3 and await _retrying(db, r["agent_id"]):
            async with (
                db.write() as c
            ):  # DELIVERY-LOOP C: a skipped doorbell is still being retried: stay on this rung
                await c.execute(
                    "UPDATE ladder_items SET due_at=? WHERE seq=? AND agent_id=? AND rung=? AND done_at IS NULL",
                    (
                        _iso(at + timedelta(seconds=BACKOFF_S[0])),
                        r["seq"],
                        r["agent_id"],
                        r["rung"],
                    ),
                )
            continue
        ring = rung == 3 and await may_ring(db, r["agent_id"])
        free_at = await _doorbell_free_at(db, r["agent_id"], at) if ring else None
        if ring and not free_at and await rules.hold_wake(db, r["agent_id"]):
            free_at = _iso(
                at + timedelta(seconds=QUIET_RETRY_S)
            )  # rule quiet_hours_no_wakes: later, not never
        if free_at:
            # W2-9: one doorbell per agent per gap DELAYS the next, it must not lose it. This rung fires once per message, so
            # the message stays where it is and takes rung 3 when the gap is over.
            async with db.write() as c:
                await c.execute(
                    "UPDATE ladder_items SET due_at=? WHERE seq=? AND agent_id=? AND rung=? AND done_at IS NULL",
                    (free_at, r["seq"], r["agent_id"], r["rung"]),
                )
            continue
        nxt = None if rung >= LAST_RUNG else _iso(at + timedelta(seconds=TIMEOUTS[rung]))
        async with db.write() as c:
            cur = await c.execute(
                "UPDATE ladder_items SET rung=?, fired=?, due_at=? WHERE seq=? AND agent_id=? AND rung=? AND done_at IS NULL",
                (
                    rung,
                    ",".join(x for x in (r["fired"], str(rung)) if x),
                    nxt,
                    r["seq"],
                    r["agent_id"],
                    r["rung"],
                ),
            )
            if not cur.rowcount:
                continue
            if ring:  # a request still waiting to be collected covers this message too
                await c.execute(
                    "INSERT INTO ladder_doorbells(agent_id, requested_at, sent_at) VALUES (?,?,NULL)"
                    " ON CONFLICT(agent_id) DO UPDATE SET requested_at=excluded.requested_at, sent_at=NULL, rings=0",
                    (r["agent_id"], _iso(at)),
                )
        taken.append((r["seq"], r["agent_id"], rung))
    await _rearm(db, at)
    return taken


async def ring_now(db: Database, agent_id: str, at: datetime | None = None) -> bool:
    """TEAM-WAKE-FROM-START: a member just registered its wake: what is already waiting for it rings through the host's
    pane-checked doorbell at once, not after the rungs' waits. True when asked for."""
    at = at or datetime.now(UTC)
    if await Limits.is_paused(db) or await rules.hold_wake(db, agent_id):
        return False
    async with db.write() as c:
        await _enrol(db, c, at)
        # decided and asked for in one turn: a doorbell handed out a moment ago is not asked for again
        if not await _unread(db, agent_id) or await _doorbell_free_at(db, agent_id, at):
            return False
        await c.execute(
            "INSERT INTO ladder_doorbells(agent_id, requested_at, sent_at) VALUES (?,?,NULL)"
            " ON CONFLICT(agent_id) DO UPDATE SET requested_at=excluded.requested_at, sent_at=NULL, rings=0",
            (agent_id, _iso(at)),
        )
    return True


async def _unread(db: Database, agent_id: str, rung: int = 0) -> bool:
    row = await db.fetchone(
        f"SELECT 1 FROM ladder_items WHERE agent_id=? AND done_at IS NULL AND undeliverable IS NULL AND rung >= ?"
        f" AND NOT ({_OVER}) LIMIT 1",
        (agent_id, rung),
    )
    return row is not None


async def _rearm(db: Database, at: datetime) -> None:
    """TEAM-WAKE-FROM-START: a doorbell is proven by a READ, not by "rung". Whatever is still unread after its rung-3 moment is
    asked for again: when the member was not ready then (still starting, state not reported) as soon as it is idle; after a typed
    one that nobody read, one gap later; after MAX_RINGS typed ones it is undeliverable("no_read") and shown as such."""
    rows = await db.fetchall(
        "SELECT DISTINCT agent_id FROM ladder_items WHERE done_at IS NULL AND undeliverable IS NULL AND rung >= 3"
    )
    for r in rows:
        agent_id = r["agent_id"]
        bell = await db.fetchone(
            "SELECT requested_at, sent_at, last_result, rings FROM ladder_doorbells WHERE agent_id=?",
            (agent_id,),
        )
        if bell is not None:
            if bell["sent_at"] is None:
                continue  # asked for and not handed out yet, or a skip waiting out its backoff
            wait = DOORBELL_GAP_S if bell["last_result"] == "rung" else NOT_READY_S
            if bell["sent_at"] > _iso(at - timedelta(seconds=wait)):
                continue
        if not await _unread(db, agent_id, 3):
            continue
        if bell is not None and bell["rings"] >= MAX_RINGS:
            async with db.write() as c:
                await c.execute(
                    "UPDATE ladder_items SET undeliverable='no_read' WHERE agent_id=? AND done_at IS NULL AND rung >= 3",
                    (agent_id,),
                )
            continue
        if not await may_ring(db, agent_id) or await rules.hold_wake(db, agent_id):
            continue
        async with db.write() as c:
            await c.execute(
                "INSERT INTO ladder_doorbells(agent_id, requested_at, sent_at) VALUES (?,?,NULL)"
                " ON CONFLICT(agent_id) DO UPDATE SET requested_at=excluded.requested_at, sent_at=NULL"
                " WHERE ladder_doorbells.sent_at IS ?",  # not one that was handed out since it was read
                (agent_id, _iso(at), bell["sent_at"] if bell is not None else None),
            )


async def collect_doorbells(
    db: Database, agent_ids: list[str], at: datetime | None = None
) -> list[str]:
    """For the team host's state report: which of its members to ring now. Each request is handed out once, and judged again at
    that moment (the member may have started working or hit a prompt since)."""
    at = at or datetime.now(UTC)
    out: list[str] = []
    for agent_id in agent_ids:
        row = await db.fetchone(
            "SELECT requested_at, retry_at FROM ladder_doorbells WHERE agent_id=? AND sent_at IS NULL",
            (agent_id,),
        )
        if row is None or (row["retry_at"] and row["retry_at"] > _iso(at)):
            continue  # nothing asked for, or a skipped ring waiting out its backoff
        unread = await db.fetchone(
            f"SELECT 1 FROM ladder_items WHERE agent_id=? AND done_at IS NULL AND NOT ({_OVER}) LIMIT 1",
            (agent_id,),
        )
        if unread is not None and await rules.hold_wake(db, agent_id):
            async with (
                db.write() as c
            ):  # held, not dropped: it stays asked for, and fresh, until the rule lifts
                await c.execute(
                    "UPDATE ladder_doorbells SET requested_at=? WHERE agent_id=? AND sent_at IS NULL",
                    (_iso(at), agent_id),
                )
            continue
        fresh = (row["retry_at"] or row["requested_at"]) > _iso(
            at - timedelta(seconds=DOORBELL_STALE_S)
        )
        ring = fresh and unread is not None and await may_ring(db, agent_id)
        async with db.write() as c:
            cur = await c.execute(
                "UPDATE ladder_doorbells SET sent_at=? WHERE agent_id=? AND sent_at IS NULL",
                (_iso(at), agent_id),
            )
        if ring and cur.rowcount:
            out.append(agent_id)
    return out


async def collect_for_host(db: Database, host: str, at: datetime | None = None) -> list[str]:
    """WAKE-IDLE-FAST: the doorbells to ring on this machine NOW, for the supervisor's one-second poll (the 30 s state report is
    too slow for them). The same hand-out as the report's: each request once, judged again at this moment."""
    rows = await db.fetchall(
        "SELECT m.agent_id FROM team_members m JOIN teams t ON t.id=m.team_id AND t.status='running' AND t.host=?"
        " WHERE m.removed_at IS NULL",
        (host,),
    )
    return await collect_doorbells(db, sorted({r["agent_id"] for r in rows}), at)


async def _retrying(db: Database, agent_id: str) -> bool:
    """A doorbell of this agent was skipped and is waiting for its next try (or is out for one): its items do not climb."""
    row = await db.fetchone(
        "SELECT 1 FROM ladder_doorbells WHERE agent_id=? AND attempts > 0 AND last_result != 'rung'",
        (agent_id,),
    )
    return row is not None


async def record_rings(
    db: Database, results: dict[str, str], allowed: set[str], at: datetime | None = None
) -> dict[str, str]:
    """DELIVERY-LOOP C: what the host did with each doorbell it was handed: `rung`, `no_pane` or `skipped:<reason>`. A ring
    that landed is settled (the item still ends only when the agent reads). A skip or a missing pane is asked for again after
    BACKOFF_S[attempts]; after the last retry the agent's open items are marked undeliverable(reason). Returns {agent: state}
    (rung | retry | undeliverable) for what was recorded. Only agents of the reporting team count; anything else is dropped."""
    at = at or datetime.now(UTC)
    done: dict[str, str] = {}
    for agent_id, result in results.items():
        if (
            agent_id not in allowed
            or not isinstance(result, str)
            or not RING_RESULT.fullmatch(result)
        ):
            continue
        async with db.write() as c:
            row = await db.fetchone(
                "SELECT attempts FROM ladder_doorbells WHERE agent_id=?", (agent_id,)
            )
            if row is None:
                continue  # nothing was asked for (a stale report)
            if result == "rung":
                await c.execute(
                    "UPDATE ladder_doorbells SET attempts=0, retry_at=NULL, last_result='rung', rings=rings+1, sent_at=COALESCE(sent_at, ?)"
                    " WHERE agent_id=?",
                    (_iso(at), agent_id),
                )
                done[agent_id] = "rung"
            elif row["attempts"] < len(BACKOFF_S):
                await c.execute(
                    "UPDATE ladder_doorbells SET attempts=attempts+1, retry_at=?, last_result=?, sent_at=NULL WHERE agent_id=?",
                    (_iso(at + timedelta(seconds=BACKOFF_S[row["attempts"]])), result, agent_id),
                )
                done[agent_id] = "retry"
            else:
                reason = result.removeprefix("skipped:")
                await c.execute(
                    "UPDATE ladder_items SET undeliverable=? WHERE agent_id=? AND done_at IS NULL",
                    (reason, agent_id),
                )
                await c.execute("DELETE FROM ladder_doorbells WHERE agent_id=?", (agent_id,))
                done[agent_id] = "undeliverable"
    return done


async def undeliverable(db: Database) -> list[dict[str, Any]]:
    """Open items the host could not ring for after every retry, per agent: the reason, how many, since when."""
    rows = await db.fetchall(
        "SELECT agent_id, MAX(undeliverable) AS reason, COUNT(*) AS n, MIN(created_at) AS since FROM ladder_items"
        f" WHERE done_at IS NULL AND undeliverable IS NOT NULL AND NOT ({_OVER}) GROUP BY agent_id ORDER BY since"
    )
    return [dict(r) for r in rows]


# This very message was pushed to a push-fed daemon that is online now. A 'delivered' receipt alone proves nothing: every
# inbox answer writes one, the hooks' own count checks included. So only for an agent that reports no session state (no team
# member state, no hook beacon: a daemon, not a hooked session) and whose stream or long-poll is live.
_PUSHED = (
    # (the room is named so that the index is used: without it this read every receipt there is, for every open item)
    "(EXISTS (SELECT 1 FROM receipt_events e WHERE e.room_id=(SELECT room_id FROM messages WHERE seq=ladder_items.seq)"
    " AND e.agent_id=ladder_items.agent_id AND e.kind='delivered' AND e.seq=ladder_items.seq)"
    " AND NOT EXISTS (SELECT 1 FROM team_member_state s WHERE s.agent_id=ladder_items.agent_id)"
    " AND NOT EXISTS (SELECT 1 FROM agent_beacons b WHERE b.agent_id=ladder_items.agent_id)"
    " AND EXISTS (SELECT 1 FROM presence p WHERE p.agent_id=ladder_items.agent_id AND (p.connected=1 OR p.heartbeat_at > ?)))"
)
LIVE_S = 120  # a heartbeat this recent is a live long-poll


async def stuck(
    db: Database, at: datetime | None = None, *, chats: bool = False
) -> list[dict[str, Any]]:
    """Rung 5, for the owner (Home and his notifications): who has not got whose message, oldest first, one line per pair;
    `top` = the newest such message. NEEDS-SIGNAL, nothing he can do about it is left out: a message pushed to a live daemon,
    one to an agent that cannot send (it can never answer), one to a chat app (a closed chat is not something that broke, and
    nobody can make it run), and traffic of test or probe agents on either side. `chats`: those of the chat apps instead,
    which Home shows under To read."""
    from hub.console.home import is_test

    rows = await db.fetchall(
        "SELECT agent_id, sender_id, COUNT(*) AS n, MIN(created_at) AS since, MAX(seq) AS top, MAX(undeliverable) AS reason"
        f" FROM ladder_items WHERE done_at IS NULL AND (rung >= {LAST_RUNG} OR undeliverable IS NOT NULL) AND NOT ({_OVER}) AND NOT {_PUSHED}"
        " AND EXISTS (SELECT 1 FROM agents a WHERE a.id=ladder_items.agent_id AND a.scopes LIKE '%\"hub:send\"%' AND a.inbox_to IS NULL"
        f" AND a.kind {'IN' if chats else 'NOT IN'} ({','.join('?' * len(ON_DEMAND_KINDS))}))"
        " GROUP BY agent_id, sender_id ORDER BY since",
        (_iso((at or datetime.now(UTC)) - timedelta(seconds=LIVE_S)), *ON_DEMAND_KINDS),
    )
    return [dict(r) for r in rows if not (is_test(r["agent_id"]) or is_test(r["sender_id"]))]


async def forget(db: Database) -> None:
    """At start with the ladder off: open items and the cursor go, so switching it on again starts from the newest message and
    nothing stays on Home meanwhile."""
    async with db.write() as c:
        await c.execute("DELETE FROM ladder_items WHERE done_at IS NULL")
        await c.execute("DELETE FROM ladder_doorbells")
        await c.execute("DELETE FROM hub_state WHERE key=?", (CURSOR_KEY,))


async def loop(db: Database, every_s: float = 2.0) -> None:
    while True:
        for again in (True, False):
            try:
                await sweep(db)
                alive.beat()
            except ReadStalled:
                log.exception("wake ladder sweep failed%s", ", retrying at once" if again else "")
                if again:
                    continue
            except Exception:
                log.exception("wake ladder sweep failed")
            break
        await asyncio.sleep(every_s)
