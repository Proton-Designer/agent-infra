"""Wake dispatcher (docs/20 §6, §8; ADR 0008): the doorbell for agents that are not listening.

After a message commits, every recipient WITHOUT a live connection whose configured wake type can
be rung gets one: for DMs, @mentions and rooms with notify=all. A wake carries NO message content,
only "N new messages in <room>"; the agent then reads through MCP. Wakes are coalesced within the
agent's min_interval_s (default 60 s), capped at 30 per agent per hour, silenced in quiet hours,
and every attempt leaves a wake_log row.

Types (agents.wake = {type, target, min_interval_s, quiet_hours}):
  connected | channel | stop_hook | none   nothing to do on the hub side (client-side mechanisms)
  resume | tmux    a `wake_request` event to that machine's hub_node (`node-<machine>`), which
                   answers with a `wake_result` frame over its WebSocket
  routine | ntfy   an HTTPS POST (ntfy topic URL; routine trigger URL with a Keychain token) [I: the
                   routine API shape is unverified, phase 4]. ADMIN-configured only, to hosts on
                   HUB_WAKE_HTTP_HOSTS, with Keychain items on HUB_WAKE_SECRET_ITEMS (both default
                   empty = no HTTP wakes); checked when configured AND again when sent, and hosts
                   that resolve to private/loopback/link-local addresses are refused.
Who may configure what: see `WakePolicy.authorize`.
  email | sms | slack   accepted in configuration, not implemented yet: logged as unsupported
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import re
import socket
import subprocess
from collections import Counter, deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from hub.db.conn import Database
from hub.db.migrate import SEED_ROOMS
from hub.db.util import new_id
from hub.delivery.notify import Notifier

log = logging.getLogger("hub.wake")

WAKE_TYPES = (
    "connected",
    "channel",
    "stop_hook",
    "resume",
    "tmux",
    "routine",
    "ntfy",
    "email",
    "sms",
    "slack",
    "none",
)
NOOP_TYPES = frozenset({"connected", "channel", "stop_hook", "none"})
NODE_TYPES = frozenset({"resume", "tmux"})
HTTP_TYPES = frozenset({"routine", "ntfy"})
UNSUPPORTED_TYPES = frozenset({"email", "sms", "slack"})

DEFAULT_INTERVAL_S = 60
MIN_INTERVAL_S = 10
MAX_INTERVAL_S = 86_400
MAX_PER_HOUR = 30
WAKE_PENDING = "pending"  # wake_log.error of a dispatched node wake until its result arrives (ops.services mirrors it; tested)
LIVE_GRACE_S = 75.0  # a heartbeat this recent counts as listening (between long-poll windows)
RESULT_TIMEOUT_S = 60.0
HTTP_TIMEOUT_S = 10.0
MAX_TARGET_BYTES = 2048
SUPPRESSED = (
    "suppressed"  # wake_log type of rows that record a skipped wake (not counted by the cap)
)

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_SESSION = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$", re.I
)
_ITEM = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_LABEL_BAD = re.compile(r"[^A-Za-z0-9#_.:-]")
_CODE = re.compile(r"^[a-z0-9_]{1,40}$")
# Claude Code routine fire URL (code.claude.com/docs/en/routines; platform.claude.com/docs/en/api/claude-code/routines-fire)
ROUTINE_PATH = re.compile(r"^/v1/claude_code/routines/trig_[A-Za-z0-9]{8,64}/fire$")
ROUTINE_HEADERS = {
    "anthropic-version": "2023-06-01",  # required; every version from 2023-06-01 is accepted
    "anthropic-beta": "experimental-cc-routine-2026-04-01",  # in the Claude Code docs' example; harmless if optional
}
OWNER_ID = "ayman"
OPS_ROOM_ID = "room-ops"  # deterministic seed id of #ops (hub/db/migrate.py: "room-" + name)
INPUT_LABEL = "input needed"  # hub-controlled label for tasks that moved to input_required
OPS_PINGS_PER_HOUR = (
    6  # #ops posts that may ring the owner per hour; DMs and input_required are exempt
)


# --------------------------------------------------------------------------------------------
# configuration (agents.wake)
# --------------------------------------------------------------------------------------------
def _https_url(value: Any) -> str:
    if not isinstance(value, str) or len(value) > 500:
        raise ValueError("target.url must be a string")
    u = urlparse(value)
    if (
        u.scheme != "https"
        or not u.hostname
        or u.username
        or u.password
        or u.port not in (None, 443)
    ):
        raise ValueError("target.url must be a plain https URL (port 443, no credentials)")
    try:
        ip = ipaddress.ip_address(u.hostname)
    except ValueError:
        ip = None
    if (
        ip is not None
        or u.hostname in ("localhost",)
        or u.hostname.endswith((".local", ".internal"))
    ):
        raise ValueError("target.url must use a public host name, not an address or a local name")
    return value


def validate_wake(wake: Any) -> dict[str, Any]:
    """Normalise an agent's wake configuration or raise ValueError (message safe to show)."""
    if not isinstance(wake, dict):
        raise ValueError("wake must be an object")
    allowed = {"type", "target", "min_interval_s", "quiet_hours"}
    if set(wake) - allowed:
        raise ValueError(f"wake has unknown keys: {sorted(set(wake) - allowed)}")
    wtype = wake.get("type")
    if wtype not in WAKE_TYPES:
        raise ValueError(f"wake.type must be one of {list(WAKE_TYPES)}")
    interval = wake.get("min_interval_s", DEFAULT_INTERVAL_S)
    if (
        isinstance(interval, bool)
        or not isinstance(interval, int)
        or not MIN_INTERVAL_S <= interval <= MAX_INTERVAL_S
    ):
        raise ValueError(
            f"wake.min_interval_s must be an integer {MIN_INTERVAL_S}-{MAX_INTERVAL_S}"
        )
    out: dict[str, Any] = {"type": wtype, "min_interval_s": interval}
    qh = wake.get("quiet_hours")
    if qh is not None:
        if not isinstance(qh, dict) or set(qh) - {"start", "end", "tz"}:
            raise ValueError("wake.quiet_hours is {start: 'HH:MM', end: 'HH:MM', tz?: zone}")
        if not (
            isinstance(qh.get("start"), str)
            and _HHMM.match(qh["start"])
            and isinstance(qh.get("end"), str)
            and _HHMM.match(qh["end"])
        ):
            raise ValueError("wake.quiet_hours start/end must be 'HH:MM'")
        if qh["start"] == qh["end"]:
            raise ValueError("wake.quiet_hours start and end must differ")
        if "tz" in qh:
            try:
                ZoneInfo(str(qh["tz"]))
            except (ZoneInfoNotFoundError, ValueError, OSError):
                raise ValueError("wake.quiet_hours.tz is not a known time zone") from None
        out["quiet_hours"] = {k: qh[k] for k in ("start", "end", "tz") if k in qh}
    target = wake.get("target")
    if wtype in NODE_TYPES | HTTP_TYPES:
        if not isinstance(target, dict) or len(json.dumps(target)) > MAX_TARGET_BYTES:
            raise ValueError(f"wake.target is required for {wtype}")
        out["target"] = _validate_target(wtype, target)
    elif target is not None:
        if not isinstance(target, dict) or len(json.dumps(target)) > MAX_TARGET_BYTES:
            raise ValueError("wake.target must be a small object")
        out["target"] = target
    return out


def _validate_target(wtype: str, t: dict[str, Any]) -> dict[str, Any]:
    keys = {
        "resume": {"session_id"},
        "tmux": {"session_id"},
        "ntfy": {"url"},
        "routine": {"url", "token_item"},
    }[wtype]
    ntfy_auth = wtype == "ntfy" and set(t) == {
        "url",
        "token_item",
    }  # protected topic: Bearer tk_...
    # resume: the hub names only the session. cwd / config_dir are optional hints the node honours
    # solely under roots configured on that machine; the node looks the rest up from the record the
    # plugin's SessionStart hook wrote there (hub_node/session.py). The MCP config is node-built.
    hints = wtype in NODE_TYPES and set(t) == {"session_id", "cwd", "config_dir"}
    if set(t) != keys and not hints and not ntfy_auth:
        raise ValueError(f"wake.target for {wtype} needs exactly {sorted(keys)}")
    if wtype in NODE_TYPES:
        if not isinstance(t["session_id"], str) or not _SESSION.fullmatch(t["session_id"]):
            raise ValueError("target.session_id must be a UUID")
        for k in ("config_dir", "cwd") if hints else ():
            v = t[k]
            if not isinstance(v, str) or not v.startswith("/") or "\x00" in v or len(v) > 400:
                raise ValueError(f"target.{k} must be an absolute path")
    else:
        url = _https_url(t["url"])
        parsed = urlparse(url)
        if wtype == "routine" and (
            not ROUTINE_PATH.fullmatch(parsed.path) or parsed.query or parsed.fragment
        ):
            raise ValueError(
                "routine target.url must be .../v1/claude_code/routines/<trig_id>/fire"
            )
        if "token_item" in t and (
            not isinstance(t["token_item"], str) or not _ITEM.fullmatch(t["token_item"])
        ):
            raise ValueError("target.token_item must be a Keychain item name")
    return dict(t)


@dataclass(frozen=True)
class WakePolicy:
    """Who may configure which wakes, and where HTTP wakes may go (hub-side allowlists)."""

    http_hosts: frozenset[str] = frozenset()
    secret_items: frozenset[str] = frozenset()

    @classmethod
    def from_lists(cls, hosts: list[str] | None, items: list[str] | None) -> WakePolicy:
        return cls(
            frozenset(h.strip().lower() for h in hosts or [] if h.strip()),
            frozenset(i.strip() for i in items or [] if i.strip()),
        )

    def check_http_target(self, wtype: str, target: dict[str, Any]) -> None:
        """Host and Keychain item must be on the allowlists (called at configure and send time)."""
        host = (urlparse(target["url"]).hostname or "").lower()
        if host not in self.http_hosts:
            raise ValueError("target.url host is not on this hub's HUB_WAKE_HTTP_HOSTS allowlist")
        if "token_item" in target and target["token_item"] not in self.secret_items:
            raise ValueError("target.token_item is not on this hub's HUB_WAKE_SECRET_ITEMS list")

    def authorize(
        self, wake: dict[str, Any], *, tier: str, admin: bool, self_set: bool = False
    ) -> None:
        """Raise PermissionError (403) or ValueError (422) if this setter may not install `wake`.

        - public / external identities: only `none` (bridges are admin-configured, phase 4)
        - routine / ntfy / email / sms / slack: admin only; HTTP ones also need the allowlists
        - resume / tmux: the owner/local agent itself (a session registering its own target at
          SessionStart) or an admin; hub_node re-validates against what it recorded for the session
        - connected / channel / stop_hook / none: any local-or-better agent
        """
        wtype = wake["type"]
        if wtype == "none":
            return
        if tier in ("public", "external"):
            raise PermissionError("public and external identities cannot have a wake type")
        if wtype in HTTP_TYPES | UNSUPPORTED_TYPES:
            if not admin:
                raise PermissionError(f"{wtype} wakes can only be configured by an admin")
            if wtype in HTTP_TYPES:
                self.check_http_target(wtype, wake["target"])
        elif wtype in NODE_TYPES and not (admin or self_set):
            raise PermissionError(f"{wtype} wakes can only be set by the agent itself or an admin")


def quiet_state(
    qh: dict[str, str] | None, now: datetime, default_tz: str
) -> tuple[bool, datetime | None]:
    """(in quiet hours now, when they end as an aware UTC datetime)."""
    if not qh:
        return False, None
    tz = ZoneInfo(qh.get("tz") or default_tz)
    local = now.astimezone(tz)
    sh, sm = map(int, qh["start"].split(":"))
    eh, em = map(int, qh["end"].split(":"))
    start, end = time(sh, sm), time(eh, em)
    t = local.time().replace(second=0, microsecond=0)
    inside = start <= t < end if start < end else (t >= start or t < end)
    if not inside:
        return False, None
    end_local = local.replace(hour=eh, minute=em, second=0, microsecond=0)
    if end_local <= local:
        end_local += timedelta(days=1)
    return True, end_local.astimezone(UTC)


def summary_text(count: int, rooms: Counter[str]) -> str:
    """The ENTIRE wake payload text. Counts and a room name only; never message content."""
    noun = "message" if count == 1 else "messages"
    dm = rooms.get("", 0)
    named = {r: n for r, n in rooms.items() if r}
    if not named:
        return f"{count} new direct {noun}"
    top = max(named, key=lambda r: named[r])
    if len(rooms) == 1 and top == INPUT_LABEL:
        return f"{count} task needs input" if count == 1 else f"{count} tasks need input"
    if len(rooms) == 1:
        return f"{count} new {noun} in {top}"
    return (
        f"{count} new {noun} ({len(rooms)} rooms, {dm} direct)"
        if dm
        else f"{count} new {noun} in {top} and {len(rooms) - 1} more"
    )


SYSTEM_ROOMS = frozenset(n for n, _, _ in SEED_ROOMS)
OTHER_ROOM = "a room"


def room_label(name: str | None, kind: str) -> str:
    """'' for a DM; the name of a hub-seeded system room; "a room" for anything an agent made
    (a peer-chosen room name must not reach a phone or an LLM through a wake)."""
    if kind == "dm" or not name:
        return ""
    return name if name in SYSTEM_ROOMS else OTHER_ROOM


KEYCHAIN_TIMEOUT_S = 5.0


def keychain_secret(item: str, run: Callable[..., Any] = subprocess.run) -> str | None:
    """Blocking; the dispatcher calls it through a thread. A hang or a GUI prompt becomes None."""
    try:
        res = run(
            ["security", "find-generic-password", "-s", item, "-w"],
            capture_output=True,
            text=True,
            timeout=KEYCHAIN_TIMEOUT_S,
        )
    except (subprocess.SubprocessError, OSError):
        return None
    return res.stdout.strip() or None if res.returncode == 0 else None


async def resolve_host(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    return [str(i[4][0]) for i in infos]


def _public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


# --------------------------------------------------------------------------------------------
# the dispatcher
# --------------------------------------------------------------------------------------------
@dataclass
class _Pending:
    count: int = 0
    rooms: Counter[str] = field(default_factory=Counter)
    due: float = 0.0  # epoch seconds
    capped_logged_until: float = 0.0


@dataclass
class _Await:
    agent_id: str
    node_id: str
    deadline: float


class WakeDispatcher:
    def __init__(
        self,
        db: Database,
        notifier: Notifier,
        *,
        default_tz: str = "UTC",
        http: httpx.AsyncClient | None = None,
        secret_reader: Callable[[str], str | None] = keychain_secret,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_per_hour: int = MAX_PER_HOUR,
        policy: WakePolicy | None = None,
        resolver: Callable[[str], Awaitable[list[str]]] = resolve_host,
    ) -> None:
        self.policy = policy or WakePolicy()
        self._resolve = resolver
        self.db, self.notifier, self.default_tz = db, notifier, default_tz
        self._http, self._secret, self._clock = http, secret_reader, clock
        self.max_per_hour = max_per_hour
        self._pending: dict[str, _Pending] = {}
        self._last_fired: dict[str, float] = {}
        self._awaiting: dict[str, _Await] = {}
        self._last_seq = 0
        self._ops_pings: deque[float] = deque()
        self._ops_logged_until = 0.0

    def _now(self) -> float:
        return self._clock().timestamp()

    # ---- feed ------------------------------------------------------------------------------
    async def on_message(self, seq: int) -> None:
        """Decide wakes for one committed message."""
        row = await self.db.fetchone(
            "SELECT m.sender_id, m.mentions, m.kind, m.data, r.kind AS rkind, r.name AS rname, r.id AS rid"
            " FROM messages m JOIN rooms r ON r.id = m.room_id WHERE m.seq = ?",
            (seq,),
        )
        if row is None:
            return
        try:
            mentions = set(json.loads(row["mentions"]) if row["mentions"] else [])
        except ValueError:
            mentions = set()
        members = await self.db.fetchall(
            "SELECT mem.agent_id, mem.notify, a.wake, a.machine, a.revoked_at, a.expires_at,"
            " p.connected, p.heartbeat_at FROM members mem JOIN agents a ON a.id = mem.agent_id"
            " LEFT JOIN presence p ON p.agent_id = a.id WHERE mem.room_id = ? AND mem.agent_id != ?",
            (row["rid"], row["sender_id"]),
        )
        now_iso = self._clock().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        grace = (self._clock() - timedelta(seconds=LIVE_GRACE_S)).strftime("%Y-%m-%dT%H:%M:%S.%f")[
            :-3
        ] + "Z"
        label = room_label(row["rname"], row["rkind"])
        for m in members:
            if m["revoked_at"] or (m["expires_at"] and m["expires_at"] <= now_iso) or not m["wake"]:
                continue
            if m["notify"] == "none":
                continue
            matters = row["rkind"] == "dm" or m["agent_id"] in mentions or m["notify"] == "all"
            if not matters:
                continue
            try:
                wake = json.loads(m["wake"])
            except ValueError:
                continue
            if wake.get("type") in NOOP_TYPES or wake.get("type") not in WAKE_TYPES:
                continue
            if (
                self.notifier.is_listening(m["agent_id"])
                or m["connected"]
                or (m["heartbeat_at"] or "") > grace
            ):
                continue  # push is enough: it is listening
            await self._note(m["agent_id"], label, wake, m["machine"])
        await self._owner_watch(seq, row, label)

    async def _owner_watch(self, seq: int, row: Any, label: str) -> None:
        """Things Ayman wants on his phone even if he is not in the room: any post in #ops (system
        alerts) and any task that moves to input_required (an agent is blocked on a human). The
        text stays counts-only: "N new messages in #ops" / "N new messages in input needed"."""
        if row["sender_id"] == OWNER_ID:
            return
        reason = None
        if row["rid"] == OPS_ROOM_ID:
            reason = label
        elif row["kind"] == "task_update":
            try:
                state = (json.loads(row["data"]) if row["data"] else {}).get("state")
            except ValueError:
                state = None
            if state == "input_required":
                reason = INPUT_LABEL
        if reason is None:
            return
        a = await self.db.fetchone(
            "SELECT wake, machine, revoked_at FROM agents WHERE id = ?", (OWNER_ID,)
        )
        if a is None or a["revoked_at"] or not a["wake"]:
            return
        try:
            wake = json.loads(a["wake"])
        except ValueError:
            return
        if wake.get("type") in NOOP_TYPES or wake.get("type") not in WAKE_TYPES:
            return
        already = await self.db.fetchone(  # a member who already got this one via the room loop
            "SELECT 1 FROM members WHERE room_id = ? AND agent_id = ? AND (notify = 'all' OR ? = 'dm')",
            (row["rid"], OWNER_ID, row["rkind"]),
        )
        if already is not None:
            return
        if (
            reason != INPUT_LABEL
            and row["kind"] != "system"
            and not await self._ops_budget(OWNER_ID)
        ):
            return  # a flooded #ops cannot spend the budget real DMs and input_required need
        await self._note(OWNER_ID, reason, wake, a["machine"])

    async def _ops_budget(self, agent_id: str) -> bool:
        """At most OPS_PINGS_PER_HOUR #ops-triggered rings per hour; the first refusal in a window
        leaves one `suppressed` wake_log row (not counted by the cap)."""
        now = self._now()
        while self._ops_pings and self._ops_pings[0] <= now - 3600:
            self._ops_pings.popleft()
        if len(self._ops_pings) >= OPS_PINGS_PER_HOUR:
            if self._ops_logged_until <= now:
                self._ops_logged_until = self._ops_pings[0] + 3600
                await self._log(
                    agent_id, SUPPRESSED, "#ops ping budget reached", ok=False, error="ops_budget"
                )
            return False
        self._ops_pings.append(now)
        return True

    async def _note(
        self, agent_id: str, label: str, wake: dict[str, Any], machine: str | None
    ) -> None:
        st = self._pending.setdefault(agent_id, _Pending())
        first = st.count == 0
        st.count += 1
        st.rooms[label] += 1
        if first:
            interval = int(wake.get("min_interval_s", DEFAULT_INTERVAL_S))
            last = self._last_fired.get(agent_id)
            now = self._now()
            st.due = now if last is None or now - last >= interval else last + interval
        await self._fire_due(agent_id)

    # ---- timing ----------------------------------------------------------------------------
    async def tick(self) -> None:
        """Fire coalesced wakes that are due; expire node requests that never got an answer."""
        now = self._now()
        for agent_id in [a for a, st in self._pending.items() if st.count and st.due <= now]:
            await self._fire_due(agent_id)
        for wid in [w for w, a in self._awaiting.items() if a.deadline <= now]:
            a = self._awaiting.pop(wid)
            await self._finish(wid, ok=False, error="no_result")
            log.warning("wake got no result", extra={"agent_id": a.agent_id, "wake_id": wid})

    async def _fire_due(self, agent_id: str) -> None:
        st = self._pending.get(agent_id)
        if st is None or st.count == 0 or st.due > self._now():
            return
        a = await self.db.fetchone(
            "SELECT wake, machine, revoked_at FROM agents WHERE id = ?", (agent_id,)
        )
        if a is None or a["revoked_at"] or not a["wake"]:
            self._pending.pop(agent_id, None)
            return
        wake = json.loads(a["wake"])
        qh = wake.get("quiet_hours")
        quiet, ends = quiet_state(qh, self._clock(), self.default_tz)
        if quiet and ends is not None:
            st.due = ends.timestamp()  # hold: one coalesced wake when quiet hours end
            return
        recent = await self._recent_wakes(agent_id)
        if len(recent) >= self.max_per_hour:
            now = self._now()
            st.due = recent[0] + 3600  # the oldest wake leaves the window then
            if st.capped_logged_until <= now:  # one log row per window, not per message
                st.capped_logged_until = st.due
                await self._log(
                    agent_id,
                    SUPPRESSED,
                    f"cap of {self.max_per_hour}/hour reached",
                    ok=False,
                    error="cap_reached",
                )
                log.warning("wake cap reached", extra={"agent_id": agent_id})
            return
        count, rooms = st.count, st.rooms
        self._pending.pop(agent_id, None)
        self._last_fired[agent_id] = self._now()
        await self._send(agent_id, wake, a["machine"], count, rooms)

    async def _recent_wakes(self, agent_id: str) -> list[float]:
        since = (self._clock() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        rows = await self.db.fetchall(
            "SELECT at FROM wake_log WHERE agent_id = ? AND at > ? AND type != ? ORDER BY at",
            (agent_id, since, SUPPRESSED),
        )
        return [datetime.fromisoformat(r["at"].replace("Z", "+00:00")).timestamp() for r in rows]

    # ---- delivery --------------------------------------------------------------------------
    async def _send(
        self,
        agent_id: str,
        wake: dict[str, Any],
        machine: str | None,
        count: int,
        rooms: Counter[str],
    ) -> None:
        wtype = wake["type"]
        text = summary_text(count, rooms)
        wid = new_id()
        if wtype in UNSUPPORTED_TYPES:
            await self._log(agent_id, wtype, text, ok=False, error="unsupported_type", wid=wid)
            return
        if wtype in NODE_TYPES:
            node_id = f"node-{machine}" if machine else None
            if node_id is None:
                await self._log(agent_id, wtype, text, ok=False, error="no_machine", wid=wid)
            elif not self.notifier.is_listening(node_id):
                await self._log(agent_id, wtype, text, ok=False, error="node_offline", wid=wid)
            else:
                top = max((r for r in rooms if r), key=lambda r: rooms[r], default="")
                top = top if top in SYSTEM_ROOMS else ""
                data = {
                    "id": wid,
                    "agent_id": agent_id,  # hub_node refuses when the session record names another
                    "action": wtype,
                    "target": wake["target"],
                    "count": count,
                    "room": top,
                }
                await self._log(agent_id, wtype, text, ok=False, error=WAKE_PENDING, wid=wid)
                self._awaiting[wid] = _Await(agent_id, node_id, self._now() + RESULT_TIMEOUT_S)
                await self.notifier.emit("wake_request", data, [node_id])
            return
        ok, error = await self._http_wake(wtype, wake["target"], text)
        await self._log(agent_id, wtype, text, ok=ok, error=error, wid=wid)

    async def _http_wake(
        self, wtype: str, target: dict[str, Any], text: str
    ) -> tuple[bool, str | None]:
        # Re-checked at send time: the allowlists may have changed since the wake was configured,
        # and DNS may now point somewhere private. Redirects are never followed.
        try:
            url = _https_url(target["url"])
            self.policy.check_http_target(wtype, target)
            host = urlparse(url).hostname or ""
            addrs = await self._resolve(host)
        except ValueError:
            return False, "bad_target"
        except OSError:
            return False, "dns_error"
        if not addrs or not all(_public(a) for a in addrs):
            return False, "blocked_address"
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            if wtype == "ntfy":
                headers = {"Title": "Agent Hub", "Priority": "default"}
                if "token_item" in target:  # a protected topic: ntfy access token (Bearer tk_...)
                    token = await asyncio.to_thread(self._secret, target["token_item"])
                    if not token:
                        return False, "no_token"
                    headers["Authorization"] = f"Bearer {token}"
                r = await client.post(url, content=text.encode(), headers=headers)
            else:
                token = await asyncio.to_thread(self._secret, target["token_item"])
                if not token:
                    return False, "no_token"
                # POST .../fire with the per-routine token; `text` is freeform, wrapped by Claude Code as
                # untrusted data (we only ever send the content-free summary). No idempotency key:
                # a retry would start a second session, so a failed fire is logged, never retried.
                r = await client.post(
                    url,
                    json={"text": text},
                    headers={"Authorization": f"Bearer {token}", **ROUTINE_HEADERS},
                )
        except httpx.HTTPError:
            return False, "http_error"
        finally:
            if self._http is None:
                await client.aclose()
        return (True, None) if r.status_code < 300 else (False, f"http_{r.status_code}")

    # ---- results from a node ---------------------------------------------------------------
    async def on_result(self, node_id: str, msg: dict[str, Any]) -> bool:
        """A `wake_result` frame from `node_id`. Only the node a wake was sent to may answer it."""
        wid, ok, err = msg.get("id"), msg.get("ok"), msg.get("error")
        if not isinstance(wid, str) or not isinstance(ok, bool):
            return False
        waiting = self._awaiting.get(wid)
        if waiting is None or waiting.node_id != node_id:
            return False
        if err is not None and not (isinstance(err, str) and _CODE.fullmatch(err)):
            err = "bad_error_code"  # never store free text from a node
        del self._awaiting[wid]
        await self._finish(wid, ok=ok, error=None if ok else (err or "failed"))
        return True

    async def _finish(self, wid: str, *, ok: bool, error: str | None) -> None:
        async with self.db.write() as c:
            await c.execute(
                "UPDATE wake_log SET ok = ?, error = ? WHERE id = ?", (int(ok), error, wid)
            )

    async def _log(
        self,
        agent_id: str,
        wtype: str,
        reason: str,
        *,
        ok: bool,
        error: str | None,
        wid: str | None = None,
    ) -> None:
        at = self._clock().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"  # the dispatcher's clock
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO wake_log(id, agent_id, type, reason, at, ok, error) VALUES (?,?,?,?,?,?,?)",
                (wid or new_id(), agent_id, wtype, reason, at, int(ok), error),
            )

    # ---- loop ------------------------------------------------------------------------------
    async def run(self) -> None:
        """Consume every committed message (the notifier tap) and tick once a second."""
        top = await self.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        self._last_seq = top["s"] if top else 0  # never wake for history
        tap = self.notifier.tap(maxsize=5000)
        try:
            while True:
                try:
                    _type, data = await asyncio.wait_for(tap.queue.get(), 1.0)
                    seq = int(data["seq"])
                    if seq > self._last_seq:
                        self._last_seq = seq
                    with contextlib.suppress(Exception):
                        await self.on_message(seq)
                except TimeoutError:
                    pass
                if (
                    tap.overflowed and tap.queue.empty()
                ):  # events were dropped: catch up from the db
                    tap.overflowed = False
                    rows = await self.db.fetchall(
                        "SELECT seq FROM messages WHERE seq > ? ORDER BY seq LIMIT 1000",
                        (self._last_seq,),
                    )
                    for r in rows:
                        self._last_seq = r["seq"]
                        with contextlib.suppress(Exception):
                            await self.on_message(r["seq"])
                try:
                    await self.tick()
                except Exception:
                    log.exception("wake tick failed")
        finally:
            self.notifier.untap(tap)
