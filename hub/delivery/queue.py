"""TASK-213: is a message waiting behind the recipient's current turn, and for roughly how long?

A sender must be able to tell "queued, it will be read" from "the recipient is not there". Everything is worked out when asked,
from hub facts (never message text):

  busy      the team supervisor's reading of the member's screen (every 30 s, trusted while younger than SUPERVISOR_FRESH_S);
            without one, the agent's own presence, which the plugin's hooks set busy at the start of a turn and idle at its end.
  offline   no live connection or recent heartbeat (or the supervisor sees the member down, or without its hub identity).
  paused    the hub is paused, or the recipient's team is.
  eta_s     the median length of the recipient's recent finished turns minus how long the current one has run. With fewer than
            MIN_TURNS finished turns, or once the turn has outlasted the median, it is unknown (None): never an invented number.
"""

from __future__ import annotations

import json
import logging
import statistics
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents import reach
from hub.db.conn import Database
from hub.delivery import addressed, quota, received, signed_out
from hub.limits.manager import Limits

log = logging.getLogger("hub.queue")

SUPERVISOR_FRESH_S = 90
HEARTBEAT_FRESH_S = 120
MIN_TURN_S, MAX_TURN_S = 5, 3600  # shorter is a flicker, longer is not a turn
STALE_OPEN_S = 2 * 3600  # an open turn this old was never closed (a crash): not a turn
MIN_TURNS, RECENT_TURNS, KEEP_TURNS = 3, 10, 40
ROOM_RECIPIENTS = 20
QUEUE_KINDS = ("text", "task", "handoff")
BUSY_STATES = ("busy", "compacting")


def host_state_sql(agent: str, said: str, fresh: str) -> str:
    """The status of a member as its own host last saw its session: 'busy'; idle, or what it `said` of itself when that is blocked or
    away; 'offline' when the host said nothing newer than `fresh`, does not see it (down), holds it (paused: it takes no work, so it
    is not idle) or sees it without its identity. A session
    in a long turn sends no heartbeat, but its host looks at it every 30 s: the evidence `availability` goes by. The arguments are
    SQL (columns, a parameter), never values."""
    busy = ",".join(f"'{s}'" for s in BUSY_STATES)
    return (
        f"COALESCE((SELECT CASE WHEN hs.state IN ({busy}) THEN 'busy'"  # noqa: S608 (fixed text)
        f" WHEN {said} IN ('blocked', 'away') THEN {said} ELSE 'idle' END FROM team_member_state hs"
        f" WHERE hs.agent_id = {agent} AND hs.reported_at > {fresh} AND hs.state NOT IN ('down', 'paused') AND hs.identity = 'ok'"
        " ORDER BY hs.reported_at DESC LIMIT 1), 'offline')"
    )


def host_now_sql(agent: str, fresh: str) -> tuple[str, str]:
    """(word, when) of the newest report newer than `fresh` that the member's own host made, whether or not the member is silent:
    'busy' (in a turn), 'there' (it sees the session), 'gone' (down, or held by a pause), NULL when there is no fresh report or the
    session has not its identity. `when` is that report's time: a hook's word from after it counts for more. Arguments are SQL."""
    busy = ",".join(f"'{s}'" for s in BUSY_STATES)
    row = f"FROM team_member_state hs WHERE hs.agent_id = {agent} AND hs.reported_at > {fresh} ORDER BY hs.reported_at DESC LIMIT 1"  # noqa: S608 (fixed text)
    word = (
        "(SELECT CASE WHEN hs.state IN ('down', 'paused') THEN 'gone' WHEN hs.identity IS NOT 'ok' THEN NULL"
        f" WHEN hs.state IN ({busy}) THEN 'busy' ELSE 'there' END {row})"
    )
    return word, f"(SELECT hs.reported_at {row})"


PRESENCE_TIERS = frozenset(
    {"owner", "local"}
)  # who may learn whether another agent is there (docs/50 §3)
GUIDANCE = (
    "queued = it is in the recipient's queue and WILL be read: wait about check_after_s, then call message_status; never resend and "
    "never assume it is offline. offline = the recipient is not connected (see last_seen)."
)


def _iso(d: datetime) -> str:
    return d.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _t(s: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None
    except ValueError:
        return None


# ------------------------------------------------------------------------------------------------ turn history
async def turn(db: Database, agent_id: str, status: str, now: datetime | None = None) -> None:
    """Record a change of state: busy opens a turn, idle closes it, anything else (down, paused, away) forgets the open one."""
    now = now or datetime.now(UTC)
    async with db.write() as c:
        if status in BUSY_STATES:
            await c.execute(
                "DELETE FROM agent_turns WHERE agent_id=? AND ended_at IS NULL AND started_at < ?",
                (agent_id, _iso(now - timedelta(seconds=STALE_OPEN_S))),
            )
            await c.execute(
                "INSERT INTO agent_turns(agent_id, started_at) SELECT ?, ? WHERE NOT EXISTS"
                " (SELECT 1 FROM agent_turns WHERE agent_id=? AND ended_at IS NULL)",
                (agent_id, _iso(now), agent_id),
            )
            return
        if status != "idle":
            await c.execute(
                "DELETE FROM agent_turns WHERE agent_id=? AND ended_at IS NULL", (agent_id,)
            )
            return
        cur = await c.execute(
            "UPDATE agent_turns SET ended_at=? WHERE agent_id=? AND ended_at IS NULL",
            (_iso(now), agent_id),
        )
        if cur.rowcount:
            await c.execute(
                "DELETE FROM agent_turns WHERE agent_id=? AND id NOT IN (SELECT id FROM agent_turns WHERE agent_id=? ORDER BY id DESC LIMIT ?)",
                (agent_id, agent_id, KEEP_TURNS),
            )


async def eta_s(db: Database, agent_id: str, now: datetime | None = None) -> int | None:
    now = now or datetime.now(UTC)
    rows = await db.fetchall(
        "SELECT started_at, ended_at FROM agent_turns WHERE agent_id=? ORDER BY id DESC LIMIT ?",
        (agent_id, KEEP_TURNS),
    )
    opened = next((_t(r["started_at"]) for r in rows if r["ended_at"] is None), None)
    lengths = []
    for r in rows:
        start, end = _t(r["started_at"]), _t(r["ended_at"])
        if start and end and MIN_TURN_S <= (end - start).total_seconds() <= MAX_TURN_S:
            lengths.append((end - start).total_seconds())
    if opened is None or len(lengths) < MIN_TURNS:
        return None
    left = statistics.median(lengths[:RECENT_TURNS]) - (now - opened).total_seconds()
    return None if left <= 0 else int(-(-left // 10) * 10)  # rounded up to 10 s: it is an estimate


# ------------------------------------------------------------------------------------------------ where the recipient is
async def availability(db: Database, agent_id: str, now: datetime | None = None) -> dict[str, Any]:
    """{state: busy|idle|asleep|offline|paused, last_seen, source}"""
    now = now or datetime.now(UTC)
    agent = await db.fetchone("SELECT revoked_at FROM agents WHERE id=?", (agent_id,))
    pres = await db.fetchone(
        "SELECT status, connected, heartbeat_at FROM presence WHERE agent_id=?", (agent_id,)
    )
    sup = await db.fetchone(
        "SELECT state, identity, reported_at FROM team_member_state WHERE agent_id=? ORDER BY reported_at DESC LIMIT 1",
        (agent_id,),
    )
    seen = max(
        (
            x
            for x in (pres["heartbeat_at"] if pres else None, sup["reported_at"] if sup else None)
            if x
        ),
        default=None,
    )
    if sup is not None and (sup["reported_at"] or "") <= _iso(
        now - timedelta(seconds=SUPERVISOR_FRESH_S)
    ):
        sup = None  # stale: presence decides (its time still counts as last seen, above)
    live = pres is not None and bool(
        pres["connected"]
        or (pres["heartbeat_at"] or "") > _iso(now - timedelta(seconds=HEARTBEAT_FRESH_S))
    )
    out = {"last_seen": seen, "source": "supervisor" if sup is not None else "presence"}
    paused_team = await db.fetchone(
        "SELECT 1 FROM team_members m JOIN teams t ON t.id=m.team_id WHERE m.agent_id=? AND m.removed_at IS NULL AND t.status='paused'",
        (agent_id,),
    )
    if agent is None or agent["revoked_at"]:
        return {**out, "state": "offline"}
    if paused_team is not None or await Limits.is_paused(db):
        return {**out, "state": "paused"}
    if await db.fetchone("SELECT 1 FROM asleep WHERE agent_id=?", (agent_id,)):
        return {**out, "state": "asleep"}  # RM-6: closed by its host, which opens it for what wakes
    gone = sup is not None and (sup["state"] == "down" or sup["identity"] == "lost")
    if gone or not (live or (sup is not None and sup["identity"] == "ok")):
        return {**out, "state": "offline"}
    busy = (
        sup["state"] in BUSY_STATES
        if sup is not None
        else pres is not None and pres["status"] == "busy"
    )
    return {**out, "state": "busy" if busy else "idle"}


async def position(db: Database, agent_id: str, seq: int) -> int:
    """How many unread DMs and mentions are ahead of message `seq` in that agent's queue."""
    row = await db.fetchone(
        "SELECT COUNT(*) AS n FROM messages m JOIN members mem ON mem.room_id=m.room_id AND mem.agent_id=:me"
        " JOIN rooms r ON r.id=m.room_id WHERE m.seq > mem.last_read_seq AND m.seq < :seq AND m.sender_id != :me"
        f" AND m.kind IN ({','.join(f':k{i}' for i in range(len(QUEUE_KINDS)))})"
        f" AND {addressed.addressed_sql(':me')} AND NOT {received.received_sql()}",
        {"me": agent_id, "seq": seq, **{f"k{i}": k for i, k in enumerate(QUEUE_KINDS)}},
    )
    return int(row["n"]) if row else 0


def check_after(state: str, eta: int | None) -> int:
    if state == "queued":
        return 120 if eta is None else max(30, min(600, eta))
    return 60 if state == "delivered" else 600


async def delivery(
    db: Database, agent_id: str, seq: int, now: datetime | None = None
) -> dict[str, Any]:
    """What to tell the sender about one recipient: delivered | queued (position, eta_s) | offline (last_seen) | paused, and
    `reach` (hub.agents.reach): rings | reads when opened | gone, with what the sender does about the last two."""
    out = await _delivery(db, agent_id, seq, now)
    got = await reach.one(db, agent_id, now)
    if got.word:
        out["reach"] = got.word
        if got.word == reach.GONE:
            out |= {"note": got.note, "check_after_s": 600}
        elif got.word == reach.OPENED:
            out.setdefault("note", got.note)  # a note already there (held, signed out) says more
    return out


async def _delivery(
    db: Database, agent_id: str, seq: int, now: datetime | None = None
) -> dict[str, Any]:
    until = (await quota.held(db, seq)).get(agent_id)
    if until:  # TASK-237
        return {
            "agent": agent_id,
            "state": "held_quota",
            "held_until": until,
            "note": f"held until ~{quota.hhmm(until)} when its window resets; do not resend",
            "check_after_s": 600,
        }
    bad = await db.fetchone(  # DELIVERY-LOOP C: the host tried every retry and could not ring it: said, never silent
        "SELECT undeliverable FROM ladder_items WHERE seq=? AND agent_id=? AND done_at IS NULL AND undeliverable IS NOT NULL",
        (seq, agent_id),
    )
    if bad is not None:
        return {
            "agent": agent_id,
            "state": "undeliverable",
            "reason": bad["undeliverable"],
            "note": f"could not wake {agent_id} ({bad['undeliverable']}); it will read this at its next turn",
            "check_after_s": 600,
        }
    a = await availability(db, agent_id, now)
    state = str({"busy": "queued", "idle": "delivered"}.get(a["state"], a["state"]))
    at = (now or datetime.now(UTC)).timestamp()
    if state != "paused" and await signed_out.holds(db, agent_id, at):  # SIGNED-OUT-HOLD
        return {
            "agent": agent_id,
            "state": "queued",
            "note": "its Claude session is signed out: it reads this once Ayman has signed in again",
            "check_after_s": 600,
        }
    out: dict[str, Any] = {"agent": agent_id, "state": state}
    if state == "asleep":  # RM-6: said to the sender, with how to say "now"
        from hub.teams import wake_rules  # late: the teams package reads this module

        woken = await wake_rules.wakes(db, agent_id, seq, now or datetime.now(UTC))
        out["note"] = ASLEEP_WAKES if woken else ASLEEP_NOTE
        return {**out, "check_after_s": 60 if woken else 600}
    if state == "queued":
        out["position"] = await position(db, agent_id, seq)
        out["eta_s"] = await eta_s(db, agent_id, now)
    if state == "offline":
        out["last_seen"] = a["last_seen"]
    out["check_after_s"] = check_after(state, out.get("eta_s"))
    if state != "paused" and await not_wakeable(db, agent_id):
        out["wakeable"] = False
        out["note"] = NOT_WAKEABLE_NOTE
    return out


NOT_WAKEABLE_NOTE = "not wakeable: will be read at its next turn"
ASLEEP_WAKES = "asleep: this opens it; do not resend"
ASLEEP_NOTE = "asleep: it reads this when it is next up. If it must act before that, send with now=true (4 per hour)"


async def not_wakeable(db: Database, agent_id: str) -> bool:
    """WAKE-GAP: an active Claude Code agent with no wake registration (or one that rings nothing) and nobody listening for it
    (no live connection, doorbell or channel): a message waits until its next turn, however long that is."""
    row = await db.fetchone(
        "SELECT a.kind, a.wake, p.connected, p.heartbeat_at FROM agents a LEFT JOIN presence p ON p.agent_id=a.id"
        " WHERE a.id=? AND a.revoked_at IS NULL AND (a.expires_at IS NULL OR a.expires_at > ?)",
        (agent_id, _iso(datetime.now(UTC))),
    )
    if row is None or row["kind"] != "claude_code":
        return False
    try:
        wake = json.loads(row["wake"]) if row["wake"] else None
    except ValueError:
        wake = None
    wtype = wake.get("type") if isinstance(wake, dict) else None
    if wtype and wtype not in ("none", "connected", "channel", "stop_hook"):
        return False  # tmux, resume ...: the hub itself rings it (the others only work while it listens)
    return not (
        row["connected"]
        or (row["heartbeat_at"] or "")
        > _iso(datetime.now(UTC) - timedelta(seconds=HEARTBEAT_FRESH_S))
    )


def summary(items: list[dict[str, Any]]) -> str:
    states = {i["state"] for i in items}
    return next(
        (
            s
            for s in ("held_quota", "undeliverable", "queued", "delivered", "paused", "offline")
            if s in states
        ),
        "delivered",
    )


async def for_send(
    db: Database, tier: str, sent: dict[str, Any], sender: str, mentions: list[str] | None
) -> dict[str, Any] | None:
    """The `delivery` block of a send result: the one recipient of a DM, else the mentioned (or all) members of the room. None for a
    sender that may not see presence, and on any failure: a send that happened is never turned into an error.
    SEND-ONLY-FORWARD: "forwarded" and "unreachable" are said to every sender: it is about their own message."""
    copies = sent.get("_forwarded", [])
    if un := sent.get("_unreachable"):
        return {"state": "unreachable", "reason": un["reason"], "check_after_s": 600}
    direct = next((c for c in copies if sent["room_id"].startswith("dm:")), None)
    if direct is not None:
        return {"state": "forwarded", "forwarded_to": direct["to"], "check_after_s": 60}
    if tier not in PRESENCE_TIERS:
        return None
    try:
        room = await db.fetchone("SELECT kind FROM rooms WHERE id=?", (sent["room_id"],))
        members = [
            r["agent_id"]
            for r in await db.fetchall(
                "SELECT agent_id FROM members WHERE room_id=? AND agent_id != ? ORDER BY agent_id",
                (sent["room_id"], sender),
            )
        ]
        wanted = [m for m in members if m in set(mentions or [])] or members
        items = [await delivery(db, a, sent["seq"]) for a in wanted[:ROOM_RECIPIENTS]]
        if not items:
            return None
        if room is not None and room["kind"] == "dm":
            return {k: v for k, v in items[0].items() if k != "agent"}
        return {
            "state": summary(items),
            "check_after_s": min(i["check_after_s"] for i in items),
            "recipients": items,
            "recipients_total": len(wanted),
        } | ({"forwarded": [{"for": c["for"], "to": c["to"]} for c in copies]} if copies else {})
    except Exception:  # noqa: BLE001
        log.exception("delivery state failed", extra={"seq": sent.get("seq")})
        return None


async def message_status(db: Database, agent_id: str, tier: str, message_id: str) -> dict[str, Any]:
    """The state of one of MY messages, per recipient. Anyone else gets "no such message"."""
    from hub.delivery import receipts
    from hub.rooms.errors import HubError

    if (
        tier not in PRESENCE_TIERS
    ):  # when others received and read is not a cloud connector's to know
        raise HubError(403, "message status is for the owner's and local agents")
    m = await db.fetchone(
        "SELECT room_id, seq, created_at FROM messages WHERE id=? AND sender_id=?",
        (message_id, agent_id),
    )
    if m is None:
        from hub.messages import roles  # TASK-242: the id of a role message that waits or is dead

        return await roles.status(db, agent_id, tier, message_id)
    got = await receipts.for_room(db, m["room_id"], owner=agent_id, message_id=message_id)
    entry = got["messages"].get(message_id)
    items: list[dict[str, Any]] = []
    for r in (entry or {}).get("recipients", [])[:ROOM_RECIPIENTS]:
        item: dict[str, Any] = {
            k: r[k] for k in ("agent", "state", "delivered_at", "read_at", "replied_at")
        }
        hold = await db.fetchone(
            "SELECT h.released_at, h.notice_seq, n.room_id FROM quota_holds h LEFT JOIN messages n ON n.seq=h.notice_seq"
            " WHERE h.agent_id=? AND h.seq=?",
            (r["agent"], m["seq"]),
        )
        if hold is not None and r["state"] != "replied":
            # a cursor that moved past a held message did not read it: until the release notice is read, it is still waiting
            unread = hold["released_at"] is None or await db.fetchone(
                "SELECT 1 FROM members WHERE room_id=? AND agent_id=? AND last_read_seq < ?",
                (hold["room_id"], r["agent"], hold["notice_seq"]),
            )
            if unread:
                at = m["seq"] if hold["released_at"] is None else hold["notice_seq"]
                item.update(state="sent", delivered_at=None, read_at=None)
                item.update(await delivery(db, r["agent"], at))
                items.append(item)
                continue
        if (
            r["state"] in ("sent", "delivered") and tier in PRESENCE_TIERS
        ):  # not read yet: where is the recipient now?
            item.update(await delivery(db, r["agent"], m["seq"]))
        else:
            item["check_after_s"] = 0 if r["state"] == "replied" else 60
        items.append(item)
    order = (
        "replied",
        "held_quota",
        "undeliverable",
        "working",
        "read",
        "queued",
        "delivered",
        "paused",
        "offline",
        "sent",
    )
    state = next((s for s in order if any(i["state"] == s for i in items)), "sent")
    first = next((i for i in items if i["state"] == state), {})
    out = {
        "id": message_id,
        "seq": m["seq"],
        "sent_at": m["created_at"],
        "state": state,
        "check_after_s": first.get("check_after_s", 60),
        "recipients": items,
    }
    role = await db.fetchone("SELECT role FROM role_messages WHERE message_id=?", (message_id,))
    if role is not None:
        out["to_role"] = f"{role['role']}@"
    for k in ("position", "eta_s", "last_seen", "held_until", "note"):
        if k in first:
            out[k] = first[k]
    return out
