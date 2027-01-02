"""Can an agent be rung, does it read only when somebody opens it, or is it gone? (item 32 B)

One word per agent from what the hub already holds (the session, its team and that team's host, what became of its doorbells, what it
read): nothing is probed. A sender is told at once, with the one sentence that wakes the recipient, or why not to wait. A service
that reads no messages has no word."""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from hub.agents.label import owner_label, unlabelled
from hub.agents.profile import is_provisioner
from hub.db.conn import Database

RINGS, OPENED, GONE = "rings", "reads when opened", "gone"
WAKE_LINE = "Check your hub inbox"
LIVE_S = 120  # a heartbeat this recent is a live session
HEARD_S = (
    600  # a member its host calls down may only be restarting: gone only after this much silence
)
HOST_FRESH_S = 90  # the team host reports every 30 s
ANSWER_S = 600  # a doorbell is answered when the agent read something this soon after it rang
LATELY_S = 14 * 24 * 3600
_HUB_RINGS = ("tmux", "resume", "codex", "cloud_session")  # the machine's own service rings these
_CLIENT_WAKES = ("", "none", "connected", "channel", "stop_hook")  # only heard by a live session
_NO_WINDOW = ("unknown_session", "no_pane")
_ENDED_TEAMS = ("stopped", "archived", "failed")


@dataclass(frozen=True)
class Reach:
    word: str | None  # None: a service that reads no messages
    note: str = ""  # reads when opened, gone: what the sender does about it


_RINGS = Reach(RINGS)


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _gone(why: str) -> Reach:
    return Reach(GONE, f"gone: {why}. Do not wait for an answer")


def _later(why: str) -> Reach:
    return Reach(OPENED, f"reads when opened: {why}")


def _ask(a: Any) -> Reach:
    name = owner_label(a["id"], unlabelled(a["display_name"] or ""))
    if a["kind"] == "claude_code":
        return _later(f'it sees this at its next turn; in the window of {name} say "{WAKE_LINE}"')
    return _later(f'to wake it, Ayman opens {name} and says "{WAKE_LINE}"')


def _wake_type(raw: str | None) -> str:
    try:
        got = json.loads(raw or "null")
    except ValueError:
        return ""
    return str(got.get("type") or "") if isinstance(got, dict) else ""


def _service(a: Any) -> bool:
    """A background service: it has a token to do its own work, and nothing reads what is sent to it."""
    if a["id"] == "mini-worker" or _wake_type(a["wake"]) not in _CLIENT_WAKES:
        return False
    return a["kind"] in ("system", "sdk_worker") or is_provisioner(a["id"])


def _heard(a: Any, now: datetime, within_s: int) -> bool:
    since = _iso(now - timedelta(seconds=within_s))
    return bool(a["connected"]) or max(a["heartbeat_at"] or "", a["beacon_at"] or "") > since


def _member(a: Any, teams: list[Any], now: datetime) -> Reach | None:
    """What its team says, None when that says nothing (no team, no report yet): the session then speaks for itself."""
    current = [t for t in teams if t["removed_at"] is None]
    if not current:
        if teams and a["kind"] == "claude_code" and not _heard(a, now, HEARD_S):
            return _gone("it was removed from its team")
        return None
    rank = {"running": 0, "paused": 1, "provisioning": 2}
    t = min(current, key=lambda x: rank.get(x["status"], 3))
    if t["status"] in _ENDED_TEAMS:
        return None if _heard(a, now, HEARD_S) else _gone(f"its team {t['name']} is {t['status']}")
    if t["status"] == "paused":
        return _later("its team is paused; it reads this when the team is resumed")
    if a["asleep"]:
        return Reach(RINGS, "asleep: what wakes it opens it")
    if t["state"] is None:
        return None
    if t["reported_at"] <= _iso(now - timedelta(seconds=HOST_FRESH_S)):
        if _heard(a, now, LIVE_S):
            return _RINGS
        return _later("its machine is away or asleep; it reads this when it is back")
    if t["state"] == "down" or t["identity"] == "lost":
        if _heard(a, now, HEARD_S):
            return _later("it is not up just now; it reads this when it is back")
        why = (
            "its window is no longer there" if t["state"] == "down" else "it lost its hub identity"
        )
        return _gone(why)
    if t["state"] == "paused":
        return _later("its host holds it paused; it reads this when it is resumed")
    return _RINGS


async def _answered(db: Database, agent_id: str, rings: list[Any], now: datetime) -> bool:
    """`rings`: its doorbells that went out, newest first (with a room, a message a bridge carried to it: a reply there answers
    too). The newest one old enough to judge decides; a newer one that was answered already counts at once."""
    for r in rings:
        at = datetime.fromisoformat(r["at"].replace("Z", "+00:00"))
        until = _iso(at + timedelta(seconds=ANSWER_S))
        if await db.fetchone(
            "SELECT 1 FROM receipt_events WHERE at >= ? AND at <= ? AND agent_id=? AND kind='read' LIMIT 1",
            (r["at"], until, agent_id),
        ):
            return True
        if r["room_id"] and await db.fetchone(
            "SELECT 1 FROM messages WHERE room_id=? AND seq>? AND sender_id=? AND created_at <= ? LIMIT 1",
            (r["room_id"], r["seq"], agent_id, until),
        ):
            return True
        if until < _iso(now):
            return False
    return False


async def _bridged(db: Database, a: Any, now: datetime) -> Reach:
    """A bridge carries its messages (Slack) and records no doorbell: what was sent to it and whether it answered is the proof."""
    carried = await db.fetchall(
        "SELECT m.created_at AS at, m.room_id, m.seq FROM members mem JOIN rooms r ON r.id=mem.room_id"
        " JOIN messages m ON m.room_id=mem.room_id WHERE mem.agent_id=? AND m.sender_id != ? AND m.created_at > ?"
        " AND (r.kind='dm' OR m.mentions LIKE ?) ORDER BY m.seq DESC LIMIT 5",
        (a["id"], a["id"], _iso(now - timedelta(seconds=LATELY_S)), f'%"{a["id"]}"%'),
    )
    if await _answered(db, a["id"], carried, now):
        return _RINGS
    return _later("the Slack bridge passes it on; no proof that it was read")


async def _session(db: Database, a: Any, rings: list[Any], now: datetime) -> Reach:
    """Nothing about a team: the live session, then the doorbell."""
    wake, kind = _wake_type(a["wake"]), a["kind"]
    if a["connected"] or (kind in ("claude_code", "voice") and _heard(a, now, LIVE_S)):
        return _RINGS
    if kind == "spectre":
        return await _bridged(db, a, now)
    if kind == "human" and wake not in _CLIENT_WAKES:
        return _RINGS
    if kind == "claude_code" and wake in _HUB_RINGS:
        last = next((r for r in rings if r["type"] == wake), None)
        if last is not None and not last["ok"] and last["error"] in _NO_WINDOW:
            return _gone("its window is no longer there")
        return _RINGS
    sent = [r for r in rings if r["ok"] and r["type"] == wake]
    if wake not in _CLIENT_WAKES and await _answered(db, a["id"], sent, now):
        return _RINGS
    return _ask(a)


async def many(
    db: Database, agent_ids: Collection[str] | None = None, now: datetime | None = None
) -> dict[str, Reach]:
    """{agent id: Reach} for these ids, or for every agent that was not removed."""
    now = now or datetime.now(UTC)
    ids = None if agent_ids is None else list(agent_ids)
    if ids == []:
        return {}
    marks = ",".join("?" * len(ids or []))

    def only(column: str, word: str = "AND") -> str:
        return "" if ids is None else f" {word} {column} IN ({marks})"

    args = tuple(ids or [])
    agents = await db.fetchall(
        "SELECT a.id, a.display_name, a.kind, a.wake, a.revoked_at, a.expires_at, p.connected, p.heartbeat_at,"
        " b.at AS beacon_at, EXISTS(SELECT 1 FROM asleep z WHERE z.agent_id=a.id) AS asleep"
        " FROM agents a LEFT JOIN presence p ON p.agent_id=a.id LEFT JOIN agent_beacons b ON b.agent_id=a.id"
        + (" WHERE a.revoked_at IS NULL" if ids is None else only("a.id", "WHERE")),
        args,
    )
    teams: dict[str, list[Any]] = {}
    for t in await db.fetchall(
        "SELECT m.agent_id, m.removed_at, t.name, t.status, s.state, s.identity, s.reported_at FROM team_members m"
        " JOIN teams t ON t.id=m.team_id"
        " LEFT JOIN team_member_state s ON s.team_id=m.team_id AND s.agent_id=m.agent_id"
        + only("m.agent_id", "WHERE"),
        args,
    ):
        teams.setdefault(t["agent_id"], []).append(t)
    rings: dict[str, list[Any]] = {}
    for r in await db.fetchall(
        "SELECT agent_id, type, ok, error, at, '' AS room_id, 0 AS seq FROM wake_log WHERE at > ? AND type != 'suppressed'"
        + only("agent_id")
        + " ORDER BY at DESC",
        (_iso(now - timedelta(seconds=LATELY_S)), *args),
    ):
        rings.setdefault(r["agent_id"], []).append(r)
    out: dict[str, Reach] = {}
    for a in agents:
        aid = a["id"]
        if a["revoked_at"] or (a["expires_at"] and a["expires_at"] <= _iso(now)):
            out[aid] = _gone("this identity has ended")
        elif _service(a):
            out[aid] = Reach(None)
        elif aid == "mini-worker":
            out[aid] = _RINGS  # it takes its work from the queue
        else:
            out[aid] = _member(a, teams.get(aid, []), now) or await _session(
                db, a, rings.get(aid, []), now
            )
    return out


async def one(db: Database, agent_id: str, now: datetime | None = None) -> Reach:
    return (await many(db, [agent_id], now)).get(agent_id, Reach(None))
