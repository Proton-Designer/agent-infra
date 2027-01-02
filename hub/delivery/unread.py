"""UNREAD-ALARM: Ayman hears when an agent has stopped reading what is sent to it, whatever its wake type (or none).

A. A DM, an @mention or a reply in its thread that a live agent has not RECEIVED (hub/delivery/received.py) for HUB_UNREAD_ALARM_S
   raises ONE owner alert per outage, with the likely cause from what the hub itself knows, and one all-clear when it has read.
   A message of Ayman's own that joins an open outage he was not told of with it is said once more. An agent that is quiet,
   paused or in quiet hours is not judged until that ends, however long it lasts; a message from Ayman himself does not wait. The
   doorbell-lapsed and wake-ladder alerts stay silent for an agent with an open outage. The other way round only an alert that
   interrupted him counts as told: the ladder's, once pushed. A lapsed doorbell is a line in the digest and never stands for this.
   An outage he was not told of (the mode was `shadow`, another alert stood for it) is asked again at every sweep: once the reason
   is gone he hears of it, once. One that is a day old is a line in the daily digest, never a second push.
   "Displayed" counts as received, so a session that was shown a DM or an @mention and then died is asked for separately (`silent`).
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
from hub.delivery import addressed, notices, received
from hub.messages import attention, forward, say_once, system_posts

log = logging.getLogger("hub.unread")

OWNER = system_posts.OWNER
STATE_KEY = "unread_alarm"
SILENT_KEY = "unread_silent"  # agent -> {at: when it was last shown something, first: when we noticed, told, open}
HELD_KEY = "unread_held"  # agent -> since when mail waits that is not judged yet because the agent is quiet or paused
PROBE_KEY = "reach_check"
MODES = ("off", "shadow", "on")
PROBE = "reach_probe"
PROBE_TEXT = "reachability check: no reply needed"
PROBE_LIMIT_S = 3600
LOOKBACK_S = (
    24 * 3600
)  # older unread mail is history, not a new outage (and no storm at first start)
SILENT_S = 3600  # shown something, and no sign of life at all for this long
SILENT_SURE_S = 300  # and still so this much later: a hub or a laptop that was off hears from its sessions again within it
FRESH_S = 2 * 3600  # a message of Ayman's rings him at night only this long after he wrote it
STANDING_S = 24 * 3600  # an outage this old is in the daily digest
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
    """The agents with an open outage: id -> {since, n, seen (room -> newest unread seq), alerted, owner (his own message is told)}."""
    return await _get(db, STATE_KEY)


async def probes(db: Database) -> dict[str, dict[str, Any]]:
    """The last reachability check per agent: id -> {at, room, seq, ok (None while open)}."""
    return (await _get(db, PROBE_KEY)).get("agents", {})


async def _agents(db: Database) -> dict[str, Any]:
    """Live agents that are expected to read: id -> row. Not the owner or the hub, not revoked, not past their expiry, not
    test or probe identities, not one that only sends (forward.only_sends), not one whose mail goes to another agent (`inbox_to`: the target is judged instead)."""
    from hub.console.home import is_test

    rows = await db.fetchall(
        f"SELECT a.id, a.lifecycle, a.wake, a.inbox_to, a.send_only, a.scopes, a.created_at, {forward.HAS_READ}"
        " FROM agents a WHERE revoked_at IS NULL AND kind NOT IN ('human','system')"
        " AND (expires_at IS NULL OR expires_at > ?)",
        (utc_now(),),
    )
    return {
        r["id"]: r
        for r in rows
        if r["id"] != OWNER
        and not r["inbox_to"]
        and not forward.only_sends(r)
        and not is_test(r["id"])
    }


async def _unread(
    db: Database, agent_id: str, since: str, until: dict[str, int] | None = None
) -> list[Any]:
    """What is addressed to this agent, sent at or after `since` and not received, oldest first. The reachability probe is judged
    by its own, longer, limit. `until` (room -> seq): is anything of an outage already open left, up to there? A probe counts then,
    and so does what has expired since: that is not reading it."""
    rows = await db.fetchall(
        "SELECT m.seq, m.sender_id, m.created_at, r.id AS rid FROM members mem JOIN rooms r ON r.id=mem.room_id"
        " JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
        " WHERE mem.agent_id=:me AND m.sender_id != :me AND mem.notify != 'none' AND m.created_at >= :since"
        " AND (:all OR ((m.expires_at IS NULL OR m.expires_at > :now)"
        " AND NOT (m.sender_id='system' AND COALESCE(json_extract(m.data,'$.alert'),'')=:probe)))"
        " AND NOT (m.sender_id='system' AND COALESCE(json_extract(m.data,'$.alert'),'')='unreachable')"
        f" AND {addressed.addressed_sql(':me')} AND NOT {addressed.cc_sql(':me')} "
        # what waited for the usage window is judged by its release notice, a DM of its own (quota.release)
        " AND NOT EXISTS (SELECT 1 FROM quota_holds qh WHERE qh.agent_id=:me AND qh.seq=m.seq)"
        f" AND {notices.rings_sql(':me')} AND NOT {received.received_sql()} ORDER BY m.seq",
        {
            "me": agent_id,
            "since": since,
            "now": utc_now(),
            "probe": PROBE,
            "all": int(until is not None),
        },
    )
    return rows if until is None else [r for r in rows if r["seq"] <= until.get(r["rid"], 0)]


async def _held(
    db: Database, agent: Any, now: datetime, tz: str, after_s: float = Config.after_s
) -> bool:
    """Quiet, paused or asleep on purpose: nobody is expected to read, and nothing is said until it ends."""
    from hub.delivery.wake import quiet_state
    from hub.limits.manager import Limits
    from hub.rules import service as rules
    from hub.teams import wake_rules

    if await Limits.is_paused(db):
        return True
    if await db.fetchone(
        "SELECT 1 FROM team_members tm JOIN teams t ON t.id=tm.team_id WHERE tm.agent_id=?"
        " AND tm.removed_at IS NULL AND t.status='paused'",
        (agent["id"],),
    ):
        return True
    if await db.fetchone("SELECT 1 FROM asleep WHERE agent_id=?", (agent["id"],)):
        # RM-6: with no reason to open it, it reads when it is next up. A reason it was not opened for is never silent
        return not await wake_rules.overdue(db, agent["id"], now, timedelta(seconds=after_s))
    if await rules.hold_wake(db, agent["id"]):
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
    if await db.fetchone("SELECT 1 FROM asleep WHERE agent_id=?", (agent_id,)):
        return "it is asleep and was not opened: see its team's supervisor and window"
    # a chat persona speaks through its connector's sign-in, and through one of its own while it is being moved to its own address
    door = await db.fetchone(
        "SELECT door_id FROM personas WHERE agent_id=? AND revoked_at IS NULL", (agent_id,)
    )
    signs_in = door["door_id"] if door else agent_id
    if any(r["agent_id"] == agent_id for r in await db.fetchall(CUT_OFF_SQL)):
        return "it has no sign-in left (disconnected): connect it again from its app"
    if not await db.fetchone(
        "SELECT 1 FROM tokens WHERE agent_id IN (:a,:b) AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at > :now)"
        " UNION SELECT 1 FROM oauth_refresh WHERE agent_id IN (:a,:b) AND revoked_at IS NULL AND used_at IS NULL"
        " AND expires_at > :now",
        {"a": signs_in, "b": agent_id, "now": utc_now()},
    ):
        return "its sign-in has expired or was revoked"
    try:
        wake = json.loads(agent["wake"] or "{}").get("type")
    except (ValueError, AttributeError):
        wake = None
    if wake in NO_RING:
        if not await forward.has_read(db, agent_id):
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


def _long(now: datetime, since: str) -> str:
    mins = int((now - _t(since)).total_seconds() // 60)
    return (
        f"{mins} min"
        if mins < 120
        else f"{mins // 60} h"
        if mins < 48 * 60
        else f"{mins // 1440} days"
    )


async def _label(db: Database, agent_id: str) -> str:
    row = await db.fetchone("SELECT display_name FROM agents WHERE id=?", (agent_id,))
    return owner_label(agent_id, row["display_name"] if row else None)


async def _said_elsewhere(db: Database, agent_id: str, since: str, owners: bool = False) -> bool:
    """The wake-ladder alert already interrupted Ayman about this silence (with a message of his own waiting: about that one)."""
    prefix = f"stuck:{agent_id}:" + (f"{OWNER}:" if owners else "")
    return bool(
        await db.fetchone(
            "SELECT 1 FROM attention_items WHERE substr(subject_key,1,?)=? AND created_at >= ?"
            " AND state IN ('new','pushed','queued')",
            (len(prefix), prefix, since),
        )
    )


async def _alarmed(db: Database, agent_id: str, since: str) -> bool:
    """This alarm itself told Ayman of the agent after `since`. It names every message that waits then."""
    return bool(
        await db.fetchone(
            "SELECT 1 FROM messages WHERE room_id=? AND created_at > ? AND json_extract(data,'$.alert')='unread_alarm'"
            " AND json_extract(data,'$.agent')=? LIMIT 1",
            (system_posts.OWNER_ROOM, since, agent_id),
        )
    )


async def _alert(
    db: Database, notifier: Any, agent: Any, rows: list[Any], now: datetime, why: str | None = None
) -> None:
    oldest = rows[0]
    why = why or await cause(db, agent, oldest["created_at"])
    text = (
        f"{await _label(db, agent['id'])} has not read {len(rows)} message(s) for {_long(now, oldest['created_at'])} "
        f"(oldest from {await _label(db, oldest['sender_id'])}). Likely cause: {why}."
    )
    # his own message unanswered does not wait for his quiet hours; anything else does, and so does one of his that has waited for
    # hours already (the hub was off, or a new version told what an older one did not): that is no reason to ring at night
    fresh = _iso(now - timedelta(seconds=FRESH_S))
    owners = any(r["sender_id"] == OWNER and r["created_at"] >= fresh for r in rows)

    async def told(c: Any) -> bool:
        """Kept for the all-clear. Whether it is told was decided by the caller: each outage is about other messages."""
        await say_once.bad(c, "unread", agent["id"], now, event=True)
        return True

    await system_posts.notify_owner(
        db,
        notifier,
        text,
        {"alert": "unread_alarm", "agent": agent["id"]},
        cls=attention.INTERRUPT,
        subject=f"unread:{agent['id']}:{oldest['seq']}",
        source=attention.HUB if owners else None,
        at=_iso(now),
        first=told,
    )


async def _all_clear(
    db: Database, notifier: Any, agents: dict[str, Any], open_: dict[str, Any], now: datetime
) -> None:
    """Who was told of, and has had nothing overdue for 15 minutes (say_once)."""
    for agent_id in await say_once.owed(db, "unread"):
        if agent_id not in agents:
            continue
        if agent_id in open_:  # mail waits again, whoever told of it: the 15 minutes start anew
            async with db.write() as c:
                await say_once.bad(c, "unread", agent_id, now)
            continue

        async def over(c: Any, agent_id: str = agent_id) -> bool:
            return (await say_once.good(c, "unread", agent_id, now)).tell

        await system_posts.notify_owner(
            db,
            notifier,
            f"{await _label(db, agent_id)} has read its messages again.",
            {"alert": "unread_cleared", "agent": agent_id},
            cls=attention.REPORT,
            subject=f"unread-clear:{agent_id}:{_iso(now)}",
            first=over,
        )


async def sweep(db: Database, notifier: Any, cfg: Config, now: datetime | None = None) -> None:
    """A: open, keep and close outages."""
    now = now or datetime.now(UTC)
    mode = await _mode(db, "unread_alarm_mode", cfg.alarm)
    if mode == "off" or cfg.after_s <= 0:
        return
    open_, held = await outages(db), await _get(db, HELD_KEY)
    before, held_before = json.dumps(open_, sort_keys=True), json.dumps(held, sort_keys=True)
    agents = await _agents(db)
    if told := [a for a, o in open_.items() if o["alerted"]]:  # also by a hub that kept no record
        async with db.write() as c:
            for agent_id in told:
                await say_once.seed(c, "unread", agent_id, now)
    quiet_since = await _get(db, SILENT_KEY)
    since = _iso(now - timedelta(seconds=LOOKBACK_S))
    due = _iso(now - timedelta(seconds=cfg.after_s))
    for agent_id in [a for a in open_ if a not in agents]:
        del open_[agent_id]  # revoked or expired: nothing left to tell
    held = {a: at for a, at in held.items() if a in agents}
    for agent_id, agent in agents.items():
        state = open_.get(agent_id)
        left = await _unread(db, agent_id, state.get("since", ""), state["seen"]) if state else []
        if state and not left:
            del open_[agent_id]
            state = None
        first = min(since, held.get(agent_id, since), state.get("since", since) if state else since)
        rows = await _unread(db, agent_id, first) or left
        if not rows:
            held.pop(agent_id, None)
            continue
        owners = [r for r in rows if r["sender_id"] == OWNER and r["created_at"] <= due]
        if state:
            state["n"] = len(rows)
            state["seen"].update({r["rid"]: r["seq"] for r in rows})
            if mode != "on":
                continue
            tell: list[Any] = []
            if not state["alerted"]:  # not told when it began: is there still a reason not to?
                if (
                    owners or not await _held(db, agent, now, cfg.tz, cfg.after_s)
                ) and not await _said(db, agent_id, state["since"], bool(owners), quiet_since):
                    tell = rows
            elif owners and not state.get("owner"):  # his own words joined: once
                state["owner"] = True
                first_of_his = owners[0]["created_at"]
                # `owner` is missing in a row that an older hub wrote: what it told him then counts
                if not await _said_elsewhere(
                    db, agent_id, first_of_his, True
                ) and not await _alarmed(db, agent_id, first_of_his):
                    tell = owners
            if tell:
                state["alerted"] = True
                state["owner"] = state.get("owner") or any(r["sender_id"] == OWNER for r in tell)
                await _alert(db, notifier, agent, tell, now)
                await _put(db, STATE_KEY, open_)
            continue
        if rows[0]["created_at"] > due:
            continue
        if not owners and await _held(db, agent, now, cfg.tz, cfg.after_s):
            held.setdefault(agent_id, rows[0]["created_at"])  # LOOKBACK_S must not forget it
            continue
        held.pop(agent_id, None)
        said = await _said(db, agent_id, rows[0]["created_at"], bool(owners), quiet_since)
        open_[agent_id] = {
            "since": rows[0]["created_at"],
            "n": len(rows),
            "seen": {r["rid"]: r["seq"] for r in rows},
            "alerted": mode == "on" and not said,
            # the alert names every waiting message, his included; from another alert he may know only of the others
            "owner": mode == "on" and not said and any(r["sender_id"] == OWNER for r in rows),
        }
        if open_[agent_id]["alerted"]:
            await _alert(db, notifier, agent, rows, now)
            await _put(db, STATE_KEY, open_)
    if json.dumps(held, sort_keys=True) != held_before:
        await _put(db, HELD_KEY, held)
    if json.dumps(open_, sort_keys=True) != before:
        await _put(db, STATE_KEY, open_)
    if mode == "on":
        await _all_clear(db, notifier, agents, open_, now)
    await silent(
        db, notifier, agents, {a for a, o in open_.items() if o["alerted"]}, mode, cfg, now
    )


async def _said(
    db: Database, agent_id: str, since: str, owners: bool, quiet_since: dict[str, Any]
) -> bool:
    """He knows already: from the ladder, or (not about a message of his own) that this session died."""
    died = quiet_since.get(agent_id, {})
    if not owners and died.get("told") and died.get("open"):
        return True
    return await _said_elsewhere(db, agent_id, since, owners)


# Shown something at least SILENT_S ago (:hour) and not a sign of life since: no turn, hook, call or heartbeat later than a minute
# after it (its own report of what it showed is a call), and its host does not see it running. Not one that ended its turn then,
# waits at a prompt, ended on purpose, or has used up its usage window. (One on a machine that is away is left out in `silent`.)
_AFTER = "strftime('%Y-%m-%dT%H:%M:%fZ', hs.updated_at, '+60 seconds')"
_THEN = "strftime('%Y-%m-%dT%H:%M:%fZ', hs.updated_at, '-10 seconds')"
_DIED = (
    f"SELECT a.id, hs.updated_at AS at FROM agents a JOIN hub_state hs ON hs.key='{received.SHOWN}:' || a.id"
    " WHERE hs.updated_at <= :hour AND hs.updated_at > :day"
    " AND NOT EXISTS (SELECT 1 FROM presence p WHERE p.agent_id=a.id"
    f" AND (p.connected=1 OR p.heartbeat_at > {_AFTER} OR p.status IN ('away','blocked')))"
    f" AND NOT EXISTS (SELECT 1 FROM tokens k WHERE k.agent_id=a.id AND k.last_used_at > {_AFTER})"
    " AND NOT EXISTS (SELECT 1 FROM agent_beacons b WHERE b.agent_id=a.id"
    f" AND (b.at > {_AFTER} OR (b.state != 'working' AND b.at >= {_THEN})))"
    f" AND NOT EXISTS (SELECT 1 FROM agent_turns u WHERE u.agent_id=a.id AND (u.ended_at >= {_THEN} OR u.started_at > {_AFTER}))"
    " AND NOT EXISTS (SELECT 1 FROM team_member_state s WHERE s.agent_id=a.id AND s.state != 'down'"
    f" AND s.reported_at > {_AFTER})"
    " AND NOT EXISTS (SELECT 1 FROM asleep z WHERE z.agent_id=a.id)"  # RM-6: closed on purpose, not hung
    " AND NOT EXISTS (SELECT 1 FROM agent_usage g WHERE g.agent_id=a.id AND ((g.five_hour_pct >= :full"
    " AND g.five_hour_resets_at > :now) OR (g.seven_day_pct >= :full AND g.seven_day_resets_at > :now)))"
)


async def silent(
    db: Database,
    notifier: Any,
    agents: dict[str, Any],
    told: set[str],
    mode: str,
    cfg: Config,
    now: datetime,
) -> None:
    """A session was shown a DM or an @mention and then nothing was ever heard of it again. Said once, by day (never as an alarm of
    the hub's own in his quiet hours), and forgotten at its next sign of life. A session whose channel still polls is alive here."""
    from hub.delivery import quota
    from hub.machines import service as machines

    before = await _get(db, SILENT_KEY)
    found = await db.fetchall(
        _DIED,
        {
            "hour": _iso(now - timedelta(seconds=SILENT_S)),
            "day": _iso(now - timedelta(seconds=LOOKBACK_S)),
            "now": _iso(now),
            "full": quota.HOLD_PCT,
        },
    )
    after: dict[str, Any] = {}
    for f in found:
        agent = agents.get(f["id"])
        if agent is None or f["id"] in told or await _held(db, agent, now, cfg.tz, cfg.after_s):
            continue
        if await machines.away(db, f["id"], now):
            continue  # it sleeps with its machine
        rows = await db.fetchall(
            "SELECT m.seq, m.sender_id, m.created_at FROM members mem JOIN rooms r ON r.id=mem.room_id"
            " JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
            " WHERE mem.agent_id=:me AND m.sender_id != :me AND mem.notify != 'none'"
            " AND m.created_at >= strftime('%Y-%m-%dT%H:%M:%fZ', :at, '-1 hours')"
            " AND NOT (m.sender_id='system' AND COALESCE(json_extract(m.data,'$.alert'),'') IN (:probe,'unreachable'))"
            f" AND (r.kind='dm' OR {addressed.mention_sql(':me')}) AND {received.for_me_sql()}"
            f" AND {received.displayed_sql()} AND NOT {received.read_sql()} AND NOT {received.acted_sql()} ORDER BY m.seq",
            {"me": f["id"], "at": f["at"], "probe": PROBE},
        )
        if not rows:
            continue
        kept = before.get(f["id"]) or {}
        after[f["id"]] = {
            "at": f["at"],
            "first": kept.get("first") or _iso(now),
            "told": bool(kept.get("told")),
            "open": True,
        }
        sure = _t(after[f["id"]]["first"]) <= now - timedelta(seconds=SILENT_SURE_S)
        if mode != "on" or not sure or kept.get("told"):
            continue
        await system_posts.notify_owner(
            db,
            notifier,
            f"{await _label(db, f['id'])} was shown {len(rows)} message(s) (oldest from "
            f"{await _label(db, rows[0]['sender_id'])}) and has given no sign of life for {_long(now, f['at'])}. "
            "Its session may have hung or died: look at it, or start it again.",
            {"alert": "unread_silent", "agent": f["id"]},
            cls=attention.INTERRUPT,
            subject=f"silent:{f['id']}:{f['at']}",
        )
        after[f["id"]]["told"] = True
        await _put(db, SILENT_KEY, before | after)
    for (
        agent_id,
        kept,
    ) in (
        before.items()
    ):  # told, and not judged now (paused, its laptop asleep) or alive again: never said twice
        if kept.get("told") and agent_id not in after:
            row = await db.fetchone(
                "SELECT 1 FROM hub_state WHERE key=? AND updated_at=?",
                (f"{received.SHOWN}:{agent_id}", kept["at"]),
            )
            if row is not None:  # it was shown nothing since
                after[agent_id] = {**kept, "open": False}
    if after != before:
        await _put(db, SILENT_KEY, after)


async def digest_line(db: Database, at: datetime | None = None) -> str:
    """The daily digest's line: who has not been reading for over a day. He was told once when it began; "" when there is none."""
    now = at or datetime.now(UTC)
    old = _iso(now - timedelta(seconds=STANDING_S))
    rows = sorted(
        (o["since"], a, o["n"]) for a, o in (await outages(db)).items() if o["since"] <= old
    )
    if not rows:
        return ""
    names = [f"{await _label(db, a)} ({n} unread, {_long(now, since)})" for since, a, n in rows[:5]]
    return f"Still not reading: {', '.join(names)}" + (
        f" and {len(rows) - 5} more." if len(rows) > 5 else "."
    )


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
                or await _held(db, agent, now, cfg.tz, cfg.after_s)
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
        if not await _unread(db, agent_id, p["at"], {p["room"]: p["seq"]}):
            p["ok"] = True
        elif (now - _t(p["at"])).total_seconds() >= PROBE_LIMIT_S:
            p["ok"] = False
            open_ = await outages(db)
            if mode == "on" and agent_id in agents and agent_id not in open_:
                rows = [{"seq": p["seq"], "sender_id": "system", "created_at": p["at"]}]
                said = await _said_elsewhere(db, agent_id, p["at"], False)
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
