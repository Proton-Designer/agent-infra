"""UNREAD-ALARM: Ayman hears when an agent has stopped reading what is sent to it, whatever its wake type (or none).

A. A DM or @mention left unread for HUB_UNREAD_ALARM_S by a live agent raises ONE owner alert per outage, with the likely cause
   from what the hub itself knows, and one all-clear when it has read. An agent that is quiet, paused or in quiet hours is not
   judged until that ends; a message from Ayman himself does not wait. The doorbell-lapsed and wake-ladder alerts stay silent
   for an agent with an open outage, and an outage they already reported is recorded here without a second alert.
B. Once a day (HUB_REACH_CHECK_AT, local) every permanent agent with a wake is sent a probe; read within an hour = reachable.
   Mode `shadow` records who would be asked and sends nothing. A failure is raised through A.

State is in hub_state (no tables): one row for the open outages, one for the probes. hub_state `unread_alarm_mode` /
`reach_check_mode` (off|shadow|on) override the env settings without a restart. Nothing here reads a message body."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from hub import alive
from hub.agents.label import owner_label
from hub.db.conn import Database
from hub.db.util import now as utc_now
from hub.delivery import addressed, notices
from hub.messages import attention, system_posts

log = logging.getLogger("hub.unread")

OWNER = system_posts.OWNER
STATE_KEY = "unread_alarm"
PROBE_KEY = "reach_check"
MODES = ("off", "shadow", "on")
PROBE = "reach_probe"
PROBE_TEXT = "reachability check: no reply needed"
PROBE_LIMIT_S = 3600
LOOKBACK_S = (
    24 * 3600
)  # older unread mail is history, not a new outage (and no storm at first start)
NO_RING = frozenset({None, "", "none"})


@dataclass(frozen=True)
class Config:
    after_s: int = 900
    alarm: str = "on"
    reach: str = "shadow"
    reach_at: str = "14:00"  # local host time
    tz: str = "UTC"  # for quiet_hours without their own zone (HUB_WAKE_TIMEZONE)


def _iso(d: datetime) -> str:
    return d.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _t(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


async def _get(db: Database, key: str) -> dict[str, Any]:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    try:
        data = json.loads(row["value"]) if row else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


async def _put(db: Database, key: str, value: dict[str, Any]) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'unread')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), utc_now()),
        )


async def _mode(db: Database, key: str, default: str) -> str:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (key,))
    return row["value"] if row and row["value"] in MODES else default


async def outages(db: Database) -> dict[str, dict[str, Any]]:
    """The agents with an open outage: id -> {since, n, seen (room -> newest unread seq), alerted}."""
    return await _get(db, STATE_KEY)


async def probes(db: Database) -> dict[str, dict[str, Any]]:
    """The last reachability check per agent: id -> {at, room, seq, ok (None while open)}."""
    return (await _get(db, PROBE_KEY)).get("agents", {})


async def _agents(db: Database) -> dict[str, Any]:
    """Live agents that are expected to read: id -> row. Not the owner or the hub, not revoked, not past their expiry, not
    test or probe identities, not one whose mail goes to another agent (`inbox_to`: the target is judged instead)."""
    from hub.console.home import is_test

    rows = await db.fetchall(
        "SELECT id, lifecycle, wake, inbox_to, send_only"
        " FROM agents WHERE revoked_at IS NULL AND kind NOT IN ('human','system')"
        " AND (expires_at IS NULL OR expires_at > ?)",
        (utc_now(),),
    )
    return {
        r["id"]: r
        for r in rows
        if r["id"] != OWNER and not r["inbox_to"] and not r["send_only"] and not is_test(r["id"])
    }


async def _shown(db: Database, agent_id: str) -> set[str]:
    """Ids of messages the agent's own session reported it displayed (its hooks read them in the transcript). A channel push does
    not move the read cursor, so without this every channel agent looks deaf. A push that failed or was dropped is never there."""
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (f"displayed:{agent_id}",))
    return set(json.loads(row["value"])) if row else set()


async def _unread(db: Database, agent_id: str, since: str) -> list[Any]:
    """DMs and @mentions this agent has neither read nor displayed, oldest first. The reachability probe is judged by its own,
    longer, limit."""
    rows = await db.fetchall(
        "SELECT m.id, m.seq, m.sender_id, m.created_at, r.id AS rid FROM members mem JOIN rooms r ON r.id=mem.room_id"
        " JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
        " WHERE mem.agent_id=:me AND m.sender_id != :me AND mem.notify != 'none' AND m.created_at > :since"
        " AND (m.expires_at IS NULL OR m.expires_at > :now)"
        f" AND (r.kind='dm' OR {addressed.mention_sql(':me')})"
        " AND NOT (m.sender_id='system' AND COALESCE(json_extract(m.data,'$.alert'),'') IN (:probe, 'unreachable'))"
        f" AND {notices.rings_sql(':me')} ORDER BY m.seq",
        {"me": agent_id, "since": since, "now": utc_now(), "probe": PROBE},
    )
    shown = await _shown(db, agent_id)
    return [r for r in rows if r["id"] not in shown]


async def _has_read(db: Database, agent_id: str, seen: dict[str, int]) -> bool:
    """Every room's cursor has reached what was waiting, or what is left there up to that point was displayed."""
    waiting = None
    for room, seq in seen.items():
        m = await db.fetchone(
            "SELECT last_read_seq FROM members WHERE room_id=? AND agent_id=?", (room, agent_id)
        )
        if m is None or m["last_read_seq"] >= seq:
            continue
        last = await db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,))
        if last is None or last["id"] not in await _shown(db, agent_id):
            return False
        if waiting is None:
            waiting = await _unread(db, agent_id, "")
        if any(r["rid"] == room and r["seq"] <= seq for r in waiting):
            return False
    return True


async def _held(db: Database, agent: Any, now: datetime, tz: str) -> bool:
    """Quiet or paused on purpose: nobody is expected to read, and nothing is said until it ends."""
    from hub.delivery.wake import quiet_state
    from hub.limits.manager import Limits
    from hub.rules import service as rules

    if await Limits.is_paused(db) or await rules.hold_wake(db, agent["id"]):
        return True
    if await db.fetchone(
        "SELECT 1 FROM team_members tm JOIN teams t ON t.id=tm.team_id WHERE tm.agent_id=?"
        " AND tm.removed_at IS NULL AND t.status='paused'",
        (agent["id"],),
    ):
        return True
    try:
        hours = json.loads(agent["wake"] or "{}").get("quiet_hours")
    except (ValueError, AttributeError):
        return False
    return quiet_state(hours, now, tz)[0]


async def cause(db: Database, agent: Any, oldest: str) -> str:
    """Why it is probably not reading, from facts the hub has. `oldest` = when the oldest unread message was sent."""
    from hub.console.agents import CUT_OFF_SQL

    agent_id = agent["id"]
    # a chat persona has no sign-in of its own: it speaks through its connector's
    door = await db.fetchone(
        "SELECT door_id FROM personas WHERE agent_id=? AND revoked_at IS NULL", (agent_id,)
    )
    signs_in = door["door_id"] if door else agent_id
    if any(r["agent_id"] == signs_in for r in await db.fetchall(CUT_OFF_SQL)):
        return "its sign-in was revoked (disconnected): connect it again from its app"
    if not await db.fetchone(
        "SELECT 1 FROM tokens WHERE agent_id=? AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > ?)"
        " UNION SELECT 1 FROM oauth_refresh WHERE agent_id=? AND revoked_at IS NULL AND used_at IS NULL AND expires_at > ?",
        (signs_in, utc_now(), signs_in, utc_now()),
    ):
        return "its sign-in has expired or was revoked"
    try:
        wake = json.loads(agent["wake"] or "{}").get("type")
    except (ValueError, AttributeError):
        wake = None
    if wake in NO_RING:
        if not await db.fetchone(
            "SELECT 1 FROM members WHERE agent_id=? AND last_read_seq > 0", (agent_id,)
        ):
            return "no wake and it has never read anything: a send-only address (see SEND-ONLY-FORWARD)"
        return "it has no wake, so nothing rings it"
    last = await db.fetchone(
        "SELECT ok, error, at FROM wake_log WHERE agent_id=? AND type != 'suppressed' ORDER BY at DESC LIMIT 1",
        (agent_id,),
    )
    if last is not None and not last["ok"]:
        return f"its wake ring is failing ({last['error'] or 'unknown error'})"
    if last is not None and last["at"] >= oldest:
        return "a ring was sent and never read (its receiver may be down)"
    return "no ring has gone out for it and it is not reading"


async def _label(db: Database, agent_id: str) -> str:
    row = await db.fetchone("SELECT display_name FROM agents WHERE id=?", (agent_id,))
    return owner_label(agent_id, row["display_name"] if row else None)


async def _said_elsewhere(db: Database, agent_id: str, since: str) -> bool:
    """The doorbell-lapsed or wake-ladder alert already told Ayman about this agent's silence."""
    rings = await _get(db, "wake_rings")
    if agent_id in (rings.get("lapsed") or {}):
        return True
    prefix = f"stuck:{agent_id}:"
    return bool(
        await db.fetchone(
            "SELECT 1 FROM attention_items WHERE substr(subject_key,1,?)=? AND created_at >= ?",
            (len(prefix), prefix, since),
        )
    )


async def _alert(
    db: Database, notifier: Any, agent: Any, rows: list[Any], now: datetime, why: str | None = None
) -> None:
    oldest = rows[0]
    mins = int((now - _t(oldest["created_at"])).total_seconds() // 60)
    why = why or await cause(db, agent, oldest["created_at"])
    text = (
        f"{await _label(db, agent['id'])} has not read {len(rows)} message(s) for {mins} min "
        f"(oldest from {await _label(db, oldest['sender_id'])}). Likely cause: {why}."
    )
    owners = any(r["sender_id"] == OWNER for r in rows)
    await system_posts.notify_owner(
        db,
        notifier,
        text,
        {"alert": "unread_alarm", "agent": agent["id"]},
        cls=attention.INTERRUPT,
        subject=f"unread:{agent['id']}:{oldest['seq']}",
        # his own message unanswered does not wait for his quiet hours; anything else does
        source=attention.HUB if owners else None,
    )


async def sweep(db: Database, notifier: Any, cfg: Config, now: datetime | None = None) -> None:
    """A: open, keep and close outages."""
    now = now or datetime.now(UTC)
    mode = await _mode(db, "unread_alarm_mode", cfg.alarm)
    if mode == "off" or cfg.after_s <= 0:
        return
    open_ = await outages(db)
    before = json.dumps(open_, sort_keys=True)
    agents = await _agents(db)
    since = _iso(now - timedelta(seconds=LOOKBACK_S))
    due = _iso(now - timedelta(seconds=cfg.after_s))
    for agent_id in [a for a in open_ if a not in agents]:
        del open_[agent_id]  # revoked or expired: nothing left to tell
    for agent_id, agent in agents.items():
        state = open_.get(agent_id)
        if state and await _has_read(db, agent_id, state["seen"]):
            del open_[agent_id]
            if state["alerted"] and mode == "on":
                await system_posts.notify_owner(
                    db,
                    notifier,
                    f"{await _label(db, agent_id)} has read its messages again.",
                    {"alert": "unread_cleared", "agent": agent_id},
                    cls=attention.REPORT,
                    subject=f"unread-clear:{agent_id}:{state['since']}",
                )
            state = None
        rows = await _unread(db, agent_id, since)
        if not rows:
            if state:
                state["n"] = 0
            continue
        if state:
            state["n"] = len(rows)
            state["seen"].update({r["rid"]: r["seq"] for r in rows})
            continue
        owners = [r for r in rows if r["sender_id"] == OWNER and r["created_at"] <= due]
        if rows[0]["created_at"] > due or (not owners and await _held(db, agent, now, cfg.tz)):
            continue
        said = await _said_elsewhere(db, agent_id, rows[0]["created_at"])
        if mode == "on" and not said:
            await _alert(db, notifier, agent, rows, now)
        open_[agent_id] = {
            "since": rows[0]["created_at"],
            "n": len(rows),
            "seen": {r["rid"]: r["seq"] for r in rows},
            "alerted": mode == "on" and not said,
        }
    if json.dumps(open_, sort_keys=True) != before:
        await _put(db, STATE_KEY, open_)


async def reach(db: Database, notifier: Any, cfg: Config, now: datetime | None = None) -> None:
    """B: send the day's probes, then judge the open ones."""
    now = now or datetime.now(UTC)
    mode = await _mode(db, "reach_check_mode", cfg.reach)
    if mode == "off":
        return
    data = await _get(db, PROBE_KEY)
    before = json.dumps(data, sort_keys=True)
    local = now.astimezone()
    day = local.date().isoformat()
    agents = await _agents(db)
    if cfg.reach_at and f"{local:%H:%M}" >= cfg.reach_at and data.get("day") != day:
        data = {"day": day, "agents": {}, "told": False}
        for agent_id, agent in agents.items():
            try:
                wake = json.loads(agent["wake"] or "{}").get("type")
            except (ValueError, AttributeError):
                wake = None
            if (
                agent["lifecycle"] != "permanent"
                or wake in NO_RING
                or await _held(db, agent, now, cfg.tz)
            ):
                continue
            if mode == "shadow":
                data["agents"][agent_id] = {"at": _iso(now), "room": None, "seq": None, "ok": None}
                continue
            async with db.write() as c:
                room, seq = await system_posts.insert_agent(
                    c, agent_id, PROBE_TEXT, {"alert": PROBE}, at=_iso(now)
                )
            data["agents"][agent_id] = {"at": _iso(now), "room": room, "seq": seq, "ok": None}
            await _put(db, PROBE_KEY, data)  # one at a time: a restart never probes anyone twice
            if notifier is not None:
                await notifier.publish(room, seq, [])
    for agent_id, p in (data.get("agents") or {}).items():
        if p["ok"] is not None or p["seq"] is None:  # judged, or only recorded (shadow)
            continue
        if await _has_read(db, agent_id, {p["room"]: p["seq"]}):
            p["ok"] = True
        elif (now - _t(p["at"])).total_seconds() >= PROBE_LIMIT_S:
            p["ok"] = False
            open_ = await outages(db)
            if mode == "on" and agent_id in agents and agent_id not in open_:
                rows = [{"seq": p["seq"], "sender_id": "system", "created_at": p["at"]}]
                said = await _said_elsewhere(db, agent_id, p["at"])
                if not said:
                    await _alert(db, notifier, agents[agent_id], rows, now)
                open_[agent_id] = {
                    "since": p["at"],
                    "n": 1,
                    "seen": {p["room"]: p["seq"]},
                    "alerted": not said,
                }
                await _put(db, STATE_KEY, open_)
    sent = data.get("agents") or {}
    if (
        mode == "on"
        and sent
        and not data.get("told")
        and all(p["ok"] is not None for p in sent.values())
    ):
        data["told"] = True
        key = "reach_all_ok" if all(p["ok"] for p in sent.values()) else "reach_failures"
        async with db.write() as c:
            seq = await system_posts.insert_shared(c, key)
        await system_posts.published(notifier, system_posts.OPS_ROOM, seq)
    if json.dumps(data, sort_keys=True) != before:
        await _put(db, PROBE_KEY, data)


async def loop(db: Database, notifier: Any, cfg: Config, every_s: float = 60.0) -> None:
    while True:
        await asyncio.sleep(every_s)
        well = True
        for step in (sweep, reach):
            try:
                await step(db, notifier, cfg)
            except Exception:
                log.exception("unread %s failed", step.__name__)
                well = False
        if well:
            alive.beat()
