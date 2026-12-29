"""Two-way Slack bridge for Spectre (TASK-035, ADR 0008 amended: Ayman accepted that message CONTENT for
Spectre's room/DMs passes through Slack).

Why: Instinct (Spectre) cannot add custom MCP servers, so it cannot read the hub; it IS a Slack app in a
private channel with our bot. This bridge carries content both ways over ONE channel:

OUTBOUND (hub -> Slack). Each hub message addressed to the bridged agent (DM, mention, notify=all, or a room
in HUB_SLACK_BRIDGE_ROOMS) is posted by the bot as its own Slack message: first line `[hub] from:<sender id>
room:<label>` (hub-stamped ids only; a room an agent named is shown as "room"), then the body, capped, as
PLAIN text with &, <, > escaped (a body cannot @channel/@here or fake a mention) and well-known secret shapes
redacted. Queued in the db (survives restarts), one per second, capped per hour, held for the global pause
and quiet hours. slack ts <-> hub message id is kept so a thread reply maps back.

INBOUND (Slack -> hub). conversations.history/replies are polled. ONLY the configured peer is accepted: a message whose
`user` equals the Instinct member id (HUB_SLACK_BRIDGE_PEER_USER), or, when HUB_SLACK_BRIDGE_PEER_APP_ID is set, one that
carries that APP id and a bot id (the app survives a reinstall; the user and bot ids then become the last-known values,
recorded in slack_state, a change said once in #ops). Never Ayman's, never another app's or bot's (including our own),
never edits/joins/other subtypes. A reply in the thread of a bridged message is posted
as the bridged agent into that message's room as a thread reply; a top-level message goes to the default room
(HUB_SLACK_BRIDGE_DEFAULT_ROOM, default the DM with `ayman`). It is posted through the NORMAL service path
as an external-tier agent: rate limits, size cap, hop breaker and the untrusted envelope all apply, the sender
is the token-bound agent, and nothing in the text can approve anything for Ayman. Dedupe by Slack ts in the db
(restarts never double-post); messages older than the bridge's first-run watermark are ignored. Files are not
bridged (a note line). Everything dropped is audited with a reason code, never with content.

Replaces the content-free Slack doorbell for the same agent (never both)."""

from __future__ import annotations

import asyncio
import contextlib
import html
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from hub import alive
from hub.auth.deps import AuthContext
from hub.auth.secretfile import SecretFileError, read_secret_file
from hub.bridges import mailtext
from hub.bridges.doorbell import DoorbellCore
from hub.bridges.slack_doorbell import CHANNEL_RE, USER_RE, SlackConfigError
from hub.db.conn import Database
from hub.db.migrate import SEED_ROOMS
from hub.db.util import new_id
from hub.limits import Limits
from hub.messages import service as messages
from hub.messages import system_posts
from hub.rooms import perms
from hub.rooms.errors import HubError
from hub.rooms.service import dm_room_id

log = logging.getLogger("hub.bridge.slack_bridge")
API = "https://slack.com/api/"
SYSTEM_ROOMS = frozenset(n for n, _, _ in SEED_ROOMS)
ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
HTTP_TIMEOUT_S = 15.0
SEND_GAP_S = 1.1  # Slack allows ~1 message/second/channel
BACKOFF_BASE_S, BACKOFF_MAX_S, MAX_FAILURES = 60.0, 3600.0, 6
MAX_RETRY_AFTER_S = 3600.0
THREAD_WINDOW = timedelta(days=3)  # a thread reply is looked for this long after our message
SEEN_RETENTION = timedelta(days=14)
MAX_POST_ATTEMPTS = 10
REPLAY_VERSION = "owner-app-1"  # bump to run the one-off re-check of dropped:not_peer rows again at the next start
REPLAY_WINDOW = timedelta(days=21)
DROP_ALERT_EVERY = timedelta(hours=1)
DUPLICATE_WINDOW_S = (
    120.0  # the peer's identical reply in the same thread within this long is one reply, not two
)
PERSIST_WARN_EVERY_S = 60.0  # a down db is logged once a minute (with a count), not on every flush
MAX_INBOUND_CHARS = 4000
SECRET_SHAPES = re.compile(
    r"(ahk_[A-Za-z0-9_\-]{8,}|xox[abeprs]-[A-Za-z0-9\-]{8,}|xapp-[A-Za-z0-9\-]{8,}|sk-[A-Za-z0-9_\-]{16,}"
    r"|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
ADDRESS = re.compile(r"^(?:@|to:)\s*([a-z0-9][a-z0-9._-]{0,63})(?=[\s:,]|$)[:,]?\s*(.*)$", re.S)
LINK = re.compile(r"<(https?://[^|>\s]+)(?:\|([^>]*))?>")


class _RateLimited(Exception):
    def __init__(self, wait: float) -> None:
        self.wait = wait


class _SlackError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SlackBridgeSettings:
    agent_id: str
    channel: str
    peer_user: str
    token_file: Path
    mention: str = ""
    rooms: frozenset[str] = frozenset()
    max_chars: int = 3000
    poll_s: float = 10.0
    max_per_hour: int = 60
    default_room: str = ""  # "" = the DM with `ayman`
    min_interval_s: float = 0.0
    peer_app_id: str = ""  # when set, a peer message must ALSO carry this app_id (and a bot_id)
    peer_bot_id: str = ""  # when set, ...and exactly this bot_id
    owner_user: str = ""  # Ayman's Slack member id: refused as the peer

    @classmethod
    def from_env(cls, env: dict[str, str]) -> SlackBridgeSettings:
        channel = (
            env.get("HUB_SLACK_BRIDGE_CHANNEL") or env.get("HUB_SLACK_DOORBELL_CHANNEL", "")
        ).strip()
        if not CHANNEL_RE.match(channel):
            raise SlackConfigError("HUB_SLACK_BRIDGE_CHANNEL must be a channel id like C0123ABCD")
        peer = env.get("HUB_SLACK_BRIDGE_PEER_USER", "").strip()
        if not USER_RE.match(peer):
            raise SlackConfigError(
                "HUB_SLACK_BRIDGE_PEER_USER must be the Slack member id of the bridged app (U...)"
            )
        mention = (
            env.get("HUB_SLACK_BRIDGE_MENTION") or env.get("HUB_SLACK_DOORBELL_MENTION", "")
        ).strip()
        if mention and not USER_RE.match(mention):
            raise SlackConfigError("HUB_SLACK_BRIDGE_MENTION must be a Slack user id")
        app_id = env.get("HUB_SLACK_BRIDGE_PEER_APP_ID", "").strip()
        if app_id and not re.match(r"^A[A-Z0-9]+$", app_id):
            raise SlackConfigError("HUB_SLACK_BRIDGE_PEER_APP_ID must be a Slack app id (A...)")
        bot_id = env.get("HUB_SLACK_BRIDGE_PEER_BOT_ID", "").strip()
        if bot_id and not re.match(r"^B[A-Z0-9]+$", bot_id):
            raise SlackConfigError("HUB_SLACK_BRIDGE_PEER_BOT_ID must be a Slack bot id (B...)")
        owner = env.get("HUB_SLACK_BRIDGE_OWNER_USER", "").strip()
        if owner and not USER_RE.match(owner):
            raise SlackConfigError("HUB_SLACK_BRIDGE_OWNER_USER must be a Slack member id")
        if owner and owner == peer:
            raise SlackConfigError(
                "HUB_SLACK_BRIDGE_PEER_USER is the owner's own Slack id: the peer must be the bridged app"
            )
        try:
            max_chars = int(env.get("HUB_SLACK_BRIDGE_MAX_CHARS", "3000"))
            poll = float(env.get("HUB_SLACK_BRIDGE_POLL_S", "10"))
            per_hour = int(env.get("HUB_SLACK_BRIDGE_MAX_PER_HOUR", "60"))
        except ValueError:
            raise SlackConfigError("HUB_SLACK_BRIDGE_* numbers are invalid") from None
        if not (200 <= max_chars <= 3900) or poll < 2 or per_hour < 1:
            raise SlackConfigError(
                "HUB_SLACK_BRIDGE_MAX_CHARS must be 200..3900, POLL_S >= 2, MAX_PER_HOUR >= 1"
            )
        rooms = frozenset(
            r.strip() for r in env.get("HUB_SLACK_BRIDGE_ROOMS", "").split(",") if r.strip()
        )
        data_dir = Path(env.get("HUB_DB_PATH", "data/hub.db")).expanduser().parent
        token = env.get("HUB_SLACK_BOT_TOKEN_FILE") or str(data_dir / "secrets" / "slack_bot_token")
        agent = (
            env.get("HUB_SLACK_BRIDGE_AGENT") or env.get("HUB_SLACK_DOORBELL_AGENT") or "spectre"
        ).strip()
        return cls(
            agent, channel, peer, Path(token).expanduser(), mention, rooms, max_chars, poll,
            per_hour, env.get("HUB_SLACK_BRIDGE_DEFAULT_ROOM", "").strip(), 0.0, app_id, bot_id, owner,
        )  # fmt: skip


# ----------------------------------------------------------------------------- text
def escape_out(text: str) -> str:
    """Slack's escaping rules: & < > become entities, so no <!channel>, <!here>, <@U..> or link markup can
    be formed from message text. Secret-shaped strings are redacted first."""
    t = SECRET_SHAPES.sub("[redacted]", mailtext.scrub(text))
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def clean_in(text: str) -> str:
    """Slack text -> plain text: link markup <url|label> -> `label url`, entities unescaped, invisible and
    bidi characters dropped, capped."""

    def link(m: re.Match[str]) -> str:
        label = m.group(2)
        return f"{label} {m.group(1)}" if label else m.group(1)

    t = LINK.sub(link, text)
    t = html.unescape(t.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">"))
    t = mailtext.scrub(t).strip()
    return t if len(t) <= MAX_INBOUND_CHARS else t[:MAX_INBOUND_CHARS].rstrip() + "…[truncated]"


def ts_key(ts: str) -> Decimal:
    try:
        return Decimal(ts)
    except Exception:
        return Decimal(0)


def slack_ts(t: datetime) -> str:
    return f"{int(t.timestamp())}.{int((t.timestamp() % 1) * 1_000_000):06d}"


class SlackBridge(DoorbellCore):
    def __init__(
        self,
        db: Database,
        settings: SlackBridgeSettings,
        limits: Limits,
        app_state: Any = None,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(db, limits, clock=clock)
        self.s, self.app_state, self._http = settings, app_state, http
        self.agent_id, self.min_interval_s = settings.agent_id, settings.min_interval_s
        self.notifier: Any = None
        self._out_failures = 0
        self._audited: str | None = None
        self._poll_due = 0.0
        self._poll_failures = 0
        self._attempts: dict[str, int] = {}
        self._seen: set[str] = set()
        # posted to Slack but not yet recorded in the db: hub_message_id -> (sent epoch, slack ts). Kept until
        # the write succeeds (retried on every flush): it never expires, or the message would be re-posted.
        self._sent_mem: dict[str, tuple[float, str]] = {}
        self._refused = False
        self._persist_failures = 0
        self._persist_warned = -1e18
        self.bot_user_id = ""
        self._replay_poll = False  # the first poll after a replay: looks back the whole replay window, raises no drop alert
        self.ringer: Any = None  # SlackRinger (TASK-036) when HUB_SLACK_RING_ENABLED

    async def status(self) -> dict[str, Any]:
        """Control Center panel (docs/70 §3): counts, last ok, errors, session state. No tokens, paths or text."""
        d = await self._audit_status("bridge.slack", "bridge.slack.out", "bridge.slack.post")
        d.update(
            kind="slack",
            channel=self.s.channel,
            peer_configured=bool(self.s.peer_user),
            queue_depth=self._pending.count + len(self._sent_mem),
            send_failures=self._out_failures,
            poll_failures=self._poll_failures,
            persist_failures=self._persist_failures,
            refused=self._refused,
            suppressed_reason=self._audited,
            ring=await self.ringer.status() if self.ringer is not None else None,
        )
        return d

    # ------------------------------------------------------------------ plumbing
    async def is_switched_off(self) -> bool:
        """The owner's runtime kill switch for the whole bridge (slack_state `bridge_off`=1, set from the
        console Security page). It can only turn a configured bridge OFF; env decides whether one exists."""
        return await self._state("bridge_off") == "1"

    async def _state(self, key: str) -> str | None:
        r = await self.db.fetchone("SELECT value FROM slack_state WHERE key=?", (key,))
        return r["value"] if r else None

    async def _set_state(self, key: str, value: str) -> None:
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO slack_state(key, value) VALUES (?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    async def _audit(
        self, action: str, target: str | None, detail: dict[str, Any], ok: bool
    ) -> None:
        """Reason codes, ids and counts only: never message text, never the token."""
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
                (new_id(), self._ts(), self.agent_id, action, target, json.dumps({**detail, "ok": ok})),
            )  # fmt: skip

    async def _suppress(self, reason: str) -> None:
        if self._audited == reason:
            return
        self._audited = reason
        await self._audit("bridge.slack.out_suppressed", self.s.channel, {"reason": reason}, False)

    async def _api(
        self, method: str, token: str, *, params: dict | None = None, body: dict | None = None
    ) -> dict:
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            headers = {"Authorization": f"Bearer {token}"}
            if body is not None:
                r = await client.post(
                    API + method, json=body, headers=headers, timeout=HTTP_TIMEOUT_S
                )
            else:
                r = await client.get(
                    API + method, params=params, headers=headers, timeout=HTTP_TIMEOUT_S
                )
        finally:
            if self._http is None:
                await client.aclose()
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("Retry-After", "30"))
            except ValueError:
                wait = 30.0
            raise _RateLimited(max(1.0, min(wait, MAX_RETRY_AFTER_S)))
        if r.status_code != 200:
            raise _SlackError(f"http_{r.status_code}")
        try:
            data = r.json()
        except ValueError:
            raise _SlackError("bad_response") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            code = data.get("error") if isinstance(data, dict) else None
            raise _SlackError(
                code if isinstance(code, str) and ERROR_CODE_RE.match(code) else "unknown"
            )
        return data

    def _token(self) -> str | None:
        try:
            return read_secret_file(self.s.token_file)
        except SecretFileError as e:  # the message never carries the path or content
            log.warning("slack bridge: %s", e)
            return None

    # ------------------------------------------------------------------ outbound
    async def quiet_ended(self, agent_id: str) -> None:
        """Nothing to rebuild: what this bridge carries and its ringer's pending ring are both in the database."""

    async def on_message(self, seq: int) -> None:
        row = await self._triage(seq, self.s.rooms)
        await self._set_state("out_seq", str(seq))
        if row is None or row["sender_id"] == "system":
            return
        async with self.db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO slack_out(hub_message_id, room_id, agent_id, seq, queued_at)"
                " VALUES (?,?,?,?,?)",
                (row["id"], row["room_id"], self.agent_id, seq, self._ts()),
            )
        await self.flush()

    async def _render(self, hub_message_id: str) -> str | None:
        m = await self.db.fetchone(
            "SELECT m.body, m.sender_id, m.room_id, r.kind AS rkind, r.name AS rname FROM messages m"
            " JOIN rooms r ON r.id = m.room_id WHERE m.id = ?",
            (hub_message_id,),
        )
        if m is None:
            return None
        label = mailtext.room_label(m["room_id"], m["rkind"], m["rname"], SYSTEM_ROOMS)
        sender = mailtext.SUBJECT_PART.sub("", m["sender_id"])[:64]
        body = escape_out(m["body"])
        note = ""
        if len(body) > self.s.max_chars:
            note = f"\n… [truncated: {len(body) - self.s.max_chars} more characters]"
            body = body[: self.s.max_chars].rstrip()
        mention = f" <@{self.s.mention}>" if self.s.mention else ""
        # EVERY body line is quoted with "| ": a body can never start a line with our own `[hub] from:`
        # header (the only unquoted lines are ours), so one hub agent cannot forge another sender.
        quoted = "\n".join(f"| {ln}".rstrip() for ln in body.split("\n"))
        return f"[hub] from:{sender} room:{label}{mention}\n{quoted}{note}"

    async def flush(self) -> bool:
        """Send the oldest queued message if allowed: one per call (Slack's ~1/s), in hub order."""
        p = self._pending
        now = self._clock().timestamp()
        await self._retry_persist()
        if self.ringer is not None:
            with contextlib.suppress(Exception):  # a ring problem never blocks the bridge
                await self.ringer.tick()
        if now < p.due:
            return False
        rows = await self.db.fetchall(
            "SELECT hub_message_id FROM slack_out WHERE state='pending' ORDER BY seq LIMIT 50"
        )
        row = next((r for r in rows if r["hub_message_id"] not in self._sent_mem), None)
        if row is None:
            return False
        if not await self._eligible():
            await self._suppress("agent_tier")
            return False
        if (
            await self.is_switched_off()
        ):  # the console kill switch (Security page): held, nothing is dropped
            await self._suppress("switched_off")
            return False
        if (
            why := await self._gate(wakes=False)
        ) is not None:  # this carries messages: not a doorbell
            await self._suppress(why)
            return False
        since = self._ts(self._clock() - timedelta(hours=1))
        sent_rows = await self.db.fetchall(
            "SELECT hub_message_id, sent_at FROM slack_out WHERE state='sent' AND sent_at > ?",
            (since,),
        )
        times = {
            r["hub_message_id"]: datetime.fromisoformat(
                r["sent_at"].replace("Z", "+00:00")
            ).timestamp()
            for r in sent_rows
        }
        times.update({k: t for k, (t, _ts) in self._sent_mem.items() if k not in times})
        if len(times) >= self.s.max_per_hour:
            p.due = max(now + 30, min(times.values()) + 3600)
            await self._suppress("hourly_cap")
            return False
        hid = row["hub_message_id"]
        text = await self._render(hid)
        if text is None:
            await self._mark(hid, "dropped")
            await self._audit("bridge.slack.out_dropped", hid, {"reason": "message_gone"}, False)
            return False
        token = self._token()
        if token is None:
            return await self._out_failed(hid, "token_file", now)
        try:
            data = await self._api(
                "chat.postMessage", token,
                body={"channel": self.s.channel, "text": text, "mrkdwn": False, "parse": "none",
                      "link_names": False, "unfurl_links": False, "unfurl_media": False},
            )  # fmt: skip
        except _RateLimited as e:
            p.due = now + e.wait
            await self._suppress("rate_limited")
            return False
        except _SlackError as e:
            return await self._out_failed(hid, f"slack_{e.code}", now)
        except httpx.HTTPError as e:
            log.warning("slack bridge send failed: %s", type(e).__name__)
            return await self._out_failed(hid, "network", now)
        # Settle the in-memory state BEFORE any db write: if the write below fails, the message is still
        # known as sent (no re-post storm, the cap still counts it). A crash right between the post and the
        # write can duplicate ONE message: Slack has no idempotency key for chat.postMessage.
        ts = str(data.get("ts") or "")
        self._sent_mem[hid] = (now, ts)
        self._out_failures, self._audited = 0, None
        p.due = now + SEND_GAP_S
        if self.ringer is not None:
            with contextlib.suppress(Exception):
                await self.ringer.note_post(now)
        await self._retry_persist()
        return True

    async def _retry_persist(self) -> None:
        """Record every post the db does not know about yet (a failed write is retried on the next flush,
        however long that takes: the entry only leaves memory once the row says `sent` with its slack ts)."""
        for hid, (t, ts) in list(self._sent_mem.items()):
            try:
                done = await self._persist_sent(hid, t, ts)
            except (
                Exception
            ):  # never let bookkeeping break the loop: it is retried on the next flush
                done = False
            if done:
                self._sent_mem.pop(hid, None)

    async def _persist_sent(self, hid: str, sent_epoch: float, ts: str) -> bool:
        try:
            async with self.db.write() as c:
                await c.execute(
                    "UPDATE slack_out SET state='sent', slack_ts=?, sent_at=?, last_reply_ts=? WHERE hub_message_id=?",
                    (
                        ts or None,
                        self._ts(datetime.fromtimestamp(sent_epoch, UTC)),
                        ts or None,
                        hid,
                    ),
                )
        except Exception as e:  # never re-post because bookkeeping failed: keep it and retry
            self._persist_failures += 1
            t = self._clock().timestamp()
            if t - self._persist_warned >= PERSIST_WARN_EVERY_S:  # once a minute, not once a second
                log.warning(
                    "slack bridge bookkeeping failed after a send: %s (%d failures since the last warning)",
                    type(e).__name__,
                    self._persist_failures,
                )
                self._persist_warned, self._persist_failures = t, 0
            return False
        with contextlib.suppress(
            Exception
        ):  # the audit row is best effort; the state above is what counts
            await self._audit("bridge.slack.out", hid, {}, True)
        return True

    async def _eligible(self) -> bool:
        """The bridged agent must be a public/external-tier agent and never ayman/system: Slack text is
        untrusted peer content and must never gain an owner's or a local agent's identity."""
        a = await self.db.fetchone(
            "SELECT trust_tier FROM agents WHERE id=? AND revoked_at IS NULL", (self.agent_id,)
        )
        ok = (
            a is not None
            and a["trust_tier"] in ("public", "external")
            and self.agent_id not in ("ayman", "system")
        )
        if not ok and not self._refused:
            self._refused = True
            log.error("slack bridge refused: the bridged agent must be an external-tier agent")
            with contextlib.suppress(Exception):
                await self._audit(
                    "bridge.slack.refused", self.s.channel, {"reason": "agent_tier"}, False
                )
        if ok:
            self._refused = False
        return ok

    async def _mark(self, hid: str, state: str) -> None:
        async with self.db.write() as c:
            await c.execute("UPDATE slack_out SET state=? WHERE hub_message_id=?", (state, hid))

    async def _out_failed(self, hid: str, reason: str, now: float) -> bool:
        self._out_failures += 1
        log.warning("slack bridge not sent: %s", reason)
        await self._suppress(reason)
        if self._out_failures >= MAX_FAILURES:  # a dead token never loops: give up on this message
            await self._mark(hid, "dropped")
            await self._audit(
                "bridge.slack.out_dropped", hid, {"reason": "gave_up", "last": reason}, False
            )
            self._out_failures, self._audited = 0, None
            return False
        self._pending.due = now + min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (self._out_failures - 1))
        return False

    # ------------------------------------------------------------------ inbound
    async def _ctx(self) -> AuthContext | None:
        if not await self._eligible():
            return None
        a = await self.db.fetchone(
            "SELECT id, kind, trust_tier, lifecycle, parent_id, scopes FROM agents"
            " WHERE id = ? AND revoked_at IS NULL",
            (self.agent_id,),
        )
        if a is None:
            return None
        return AuthContext(
            a["id"], a["kind"], a["trust_tier"], a["lifecycle"], a["parent_id"],
            frozenset(json.loads(a["scopes"])), "slack-bridge",
        )  # fmt: skip

    async def _start_ts(self) -> str:
        v = await self._state("start_ts")
        if v is None:
            v = slack_ts(self._clock())
            await self._set_state("start_ts", v)
        return v

    async def _mark_seen(self, ts: str, outcome: str) -> None:
        self._seen.add(ts)
        async with self.db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO slack_seen(ts, at, outcome) VALUES (?,?,?)",
                (ts, self._ts(), outcome),
            )

    async def _was_seen(self, ts: str) -> bool:
        if ts in self._seen:
            return True
        if await self.db.fetchone("SELECT 1 FROM slack_seen WHERE ts=?", (ts,)):
            self._seen.add(ts)
            return True
        return False

    async def poll_once(self) -> int:
        """One pass over the channel; returns how many Slack messages were posted into the hub."""
        now = self._clock().timestamp()
        if now < self._poll_due:
            return 0
        ctx = await self._ctx()
        if ctx is None or await Limits.is_paused(self.db) or await self.is_switched_off():
            return 0  # held, not dropped: nothing is marked seen
        token = self._token()
        if token is None:
            return 0
        start = await self._start_ts()
        try:
            cands = await self._collect(token, start)
        except _RateLimited as e:
            self._poll_due = now + e.wait
            return 0
        except (_SlackError, httpx.HTTPError) as e:
            self._poll_failures += 1
            code = e.code if isinstance(e, _SlackError) else type(e).__name__
            if self._poll_failures in (1, 10) or self._poll_failures % 100 == 0:
                log.warning("slack bridge poll failed: %s", code)
                await self._audit(
                    "bridge.slack.poll_failed", self.s.channel, {"reason": code}, False
                )
            self._poll_due = now + min(
                BACKOFF_MAX_S, self.s.poll_s * 2 ** min(self._poll_failures, 8)
            )
            return 0
        self._poll_failures = 0
        replaying, posted, summary = self._replay_poll, 0, {}
        for ts, msg, parent in sorted(cands, key=lambda c: ts_key(c[0])):
            if await self._was_seen(ts):
                continue
            outcome = await self._handle(ctx, ts, msg, parent, start, summary)
            if outcome == "retry":
                replaying = False  # the replay is not finished: the next poll looks again
                break  # keep order: the next poll tries this one first
            if outcome == "posted":
                posted += 1
            if parent is not None and parent != "foreign_thread":
                async with self.db.write() as c:
                    await c.execute(
                        "UPDATE slack_out SET last_reply_ts=? WHERE hub_message_id=? AND (last_reply_ts IS NULL OR last_reply_ts < ?)",
                        (ts, parent["hub_message_id"], ts),
                    )
        if replaying:
            self._replay_poll = False
        if summary:
            await self._audit("bridge.slack.drop_summary", self.s.channel, summary, False)
        cutoff = self._ts(self._clock() - SEEN_RETENTION)
        async with self.db.write() as c:
            await c.execute("DELETE FROM slack_seen WHERE at < ?", (cutoff,))
        return posted

    async def _collect(self, token: str, start: str) -> list[tuple[str, dict, Any]]:
        """(ts, message, parent slack_out row or None): new top-level messages and new replies in the
        threads of our own messages, from one history call (+ one replies call per thread with news)."""
        look = REPLAY_WINDOW if self._replay_poll else THREAD_WINDOW
        oldest = max(ts_key(start), ts_key(slack_ts(self._clock() - look)))
        params: dict[str, Any] = {"channel": self.s.channel, "oldest": str(oldest), "limit": 200}
        msgs: list[dict] = []
        for _ in range(3):
            d = await self._api("conversations.history", token, params=params)
            msgs += [m for m in d.get("messages", []) if isinstance(m, dict) and m.get("ts")]
            cur = (d.get("response_metadata") or {}).get("next_cursor")
            if not (d.get("has_more") and cur):
                break
            params = {**params, "cursor": cur}
        outs = {
            r["slack_ts"]: r
            for r in await self.db.fetchall(
                "SELECT hub_message_id, slack_ts, last_reply_ts FROM slack_out WHERE state='sent' AND slack_ts > ?",
                (str(oldest),),
            )
        }
        cands: list[tuple[str, dict, Any]] = []
        for m in msgs:
            ts = str(m["ts"])
            out = outs.get(ts)
            if out is not None:  # one of OUR messages: look at its thread if it has news
                latest = str(m.get("latest_reply") or "")
                if latest and ts_key(latest) > ts_key(out["last_reply_ts"] or ts):
                    d = await self._api(
                        "conversations.replies", token,
                        params={"channel": self.s.channel, "ts": ts, "oldest": out["last_reply_ts"] or ts, "limit": 200},
                    )  # fmt: skip
                    cands += [
                        (str(r["ts"]), r, out)
                        for r in d.get("messages", [])
                        if isinstance(r, dict) and r.get("ts") and str(r["ts"]) != ts
                    ]
                continue
            thread = str(m.get("thread_ts") or "")
            parent = outs.get(thread) if thread and thread != ts else None
            if thread and thread != ts and parent is None:
                cands.append((ts, m, "foreign_thread"))  # a broadcast reply under some other thread
            else:
                cands.append((ts, m, parent))
        return cands

    def _is_peer(self, m: dict) -> bool:
        """With HUB_SLACK_BRIDGE_PEER_APP_ID set the peer is the APP: a message with that app_id AND a bot_id (Slack stamps both; nobody
        in our workspace can forge them) from a user that is neither Ayman nor our own bot. A reinstalled app has a new bot user and
        bot id under the same app: still the peer (`_note_identity` records the change). Without an app id: the configured member
        id (and the bot id when set), as before."""
        user = str(m.get("user") or "")
        if user and user == self.bot_user_id:
            return False  # never our own bot
        if user and user == self.s.owner_user:
            # Instinct may be authorised under Ayman's own Slack account: then it posts as his user id, but with the app's stamp.
            # What Ayman types himself has no app_id/bot_id and stays refused; so does any other app under his user.
            return bool(
                self.s.peer_app_id
                and str(m.get("app_id") or "") == self.s.peer_app_id
                and m.get("bot_id")
            )
        if self.s.peer_app_id:
            return str(m.get("app_id") or "") == self.s.peer_app_id and bool(m.get("bot_id"))
        if user != self.s.peer_user:
            return False
        return not (self.s.peer_bot_id and str(m.get("bot_id") or "") != self.s.peer_bot_id)

    async def _note_identity(self, m: dict) -> None:
        """The peer is accepted by app: remember its user and bot ids as the last-known ones, and say ONCE, when they change, that
        they did (audit with the ids; #ops a fixed line; the owner a DM with the ids)."""
        if not self.s.peer_app_id:
            return
        user, bot = str(m.get("user") or ""), str(m.get("bot_id") or "")
        old_user = await self._state("peer_user") or self.s.peer_user
        old_bot = await self._state("peer_bot") or self.s.peer_bot_id
        if (not user or user == old_user) and (not bot or bot == old_bot):
            return
        user, bot = user or old_user, bot or old_bot
        await self._set_state("peer_user", user)
        await self._set_state("peer_bot", bot)
        detail = {
            "user_from": old_user,
            "user_to": user,
            "bot_from": old_bot,
            "bot_to": bot,
            "app": self.s.peer_app_id,
        }
        await self._audit("bridge.slack.peer_changed", self.s.channel, detail, True)
        log.warning("slack bridge: the peer's Slack identity changed (same app): accepted")
        await self._ops("slack_peer_changed")
        if user == self.s.owner_user:
            text = (
                f"Instinct now posts under your Slack account ({user}, bot {old_bot}->{bot}); accepted as Spectre because it "
                f"carries Instinct's app stamp ({self.s.peer_app_id}). Its messages stay untrusted peer content, never yours."
            )
        else:
            text = f"Spectre's Slack bot identity changed: user {old_user}->{user}, bot {old_bot}->{bot} (accepted: same app {self.s.peer_app_id})."
        with contextlib.suppress(Exception):
            await system_posts.notify_owner(
                self.db, self.notifier, text,
                {"alert": "slack_peer_changed"}, cls="report",
            )  # fmt: skip

    async def _ops(self, key: str) -> None:
        """One fixed line in #ops (every agent reads it: no ids, no content) and one notifier event."""
        seq = None
        with contextlib.suppress(Exception):
            async with self.db.write() as c:
                seq = await system_posts.insert_shared(c, key, at=self._ts())
        if self.notifier is not None and seq is not None:
            with contextlib.suppress(Exception):
                await self.notifier.publish("room-ops", seq, [])

    async def _drop_alert(self, reason: str, ts: str, m: dict, parent: Any) -> None:
        """A drop is never silent: a message that looks like a reply in a bridged thread (it comes from an app, or the peer's own
        message was dropped) raises ONE #ops line and notifier event per hour, with the reason and Slack ids in the audit log, never
        the content. Ayman's own words and our own bot's are the normal case and say nothing."""
        if self._replay_poll or parent is None or isinstance(parent, str):
            return
        user = str(m.get("user") or "")
        if user and user in (self.s.owner_user, self.bot_user_id):
            return
        if reason == "not_peer" and not (m.get("bot_id") or m.get("app_id")):
            return  # a person: not a bridged app that is being dropped
        last = await self._state("drop_alert_at")
        if (
            last is not None
            and self._clock().timestamp() - float(last) < DROP_ALERT_EVERY.total_seconds()
        ):
            return
        await self._set_state("drop_alert_at", str(self._clock().timestamp()))
        await self._audit(
            "bridge.slack.drop_alert", self.s.channel,
            {"reason": reason, "slack_ts": ts, "user": user, "bot_id": str(m.get("bot_id") or ""), "app_id": str(m.get("app_id") or "")}, False,
        )  # fmt: skip
        await self._ops("slack_reply_dropped")

    async def _replay(self) -> None:
        """Once after a change of the acceptance rule (REPLAY_VERSION): the replies dropped as not_peer in the last week are looked at
        again with the rule as it is now. Their rows are forgotten and the threads they were in are re-read from the start, so those
        that pass are posted into their threads; the rest are dropped again. Nothing posts twice: what was posted is remembered by
        ts (slack_seen and the message's own bridge.slack_ts)."""
        if await self._state("replay_v") == REPLAY_VERSION:
            return
        cutoff = self._ts(self._clock() - REPLAY_WINDOW)
        oldest = str(ts_key(slack_ts(self._clock() - REPLAY_WINDOW)))
        async with self.db.write() as c:
            cur = await c.execute(
                "DELETE FROM slack_seen WHERE outcome='dropped:not_peer' AND at >= ?", (cutoff,)
            )
            rows = cur.rowcount
            await c.execute(
                "UPDATE slack_out SET last_reply_ts=NULL WHERE state='sent' AND slack_ts > ?",
                (oldest,),
            )
        self._seen.clear()
        self._replay_poll = True
        await self._set_state("replay_v", REPLAY_VERSION)
        await self._audit(
            "bridge.slack.replay", self.s.channel, {"rows": rows, "version": REPLAY_VERSION}, True
        )

    async def _handle(
        self, ctx: AuthContext, ts: str, m: dict, parent: Any, start: str, summary: dict
    ) -> str:
        """posted | dropped | retry. A message from anyone but the configured peer is dropped first."""

        def count(reason: str) -> None:
            summary[reason] = summary.get(reason, 0) + 1

        if not self._is_peer(m):
            await self._mark_seen(ts, "dropped:not_peer")  # Ayman, our own bot, other apps, joins
            count("not_peer")
            await self._drop_alert("not_peer", ts, m, parent)
            return "dropped"
        await self._note_identity(m)
        if m.get("subtype") not in (None, "thread_broadcast", "file_share"):
            await self._mark_seen(ts, "dropped:subtype")
            count("subtype")
            await self._drop_alert("subtype", ts, m, parent)
            return "dropped"
        if ts_key(ts) <= ts_key(start):
            await self._mark_seen(ts, "dropped:before_start")
            return "dropped"
        text = clean_in(str(m.get("text") or ""))
        files = m.get("files") or []
        if files and text:
            text += f"\n[{len(files)} attachment(s) not bridged]"
        reason = None
        if parent == "foreign_thread":
            reason = "thread_not_bridged"
        elif not text:
            reason = "files_only" if files else "empty"
        if reason:
            await self._mark_seen(ts, f"dropped:{reason}")
            await self._audit(
                "bridge.slack.drop", self.s.channel, {"reason": reason, "slack_ts": ts}, False
            )
            return "dropped"
        already = await self.db.fetchone(
            "SELECT 1 FROM messages WHERE sender_id = ? AND json_extract(data, '$.bridge.slack_ts') = ?",
            (self.agent_id, ts),
        )
        sent = None
        if already is None:
            data = {"bridge": {"via": "slack", "slack_ts": ts}}
            try:
                if parent is not None and not isinstance(parent, str):
                    row = await self.db.fetchone(
                        "SELECT id, room_id, thread_root FROM messages WHERE id=?",
                        (parent["hub_message_id"],),
                    )
                    if row is None:
                        await self._mark_seen(ts, "dropped:parent_gone")
                        await self._audit(
                            "bridge.slack.drop",
                            self.s.channel,
                            {"reason": "parent_gone", "slack_ts": ts},
                            False,
                        )
                        return "dropped"
                    if await self._duplicate(row["thread_root"] or row["id"], text, ts):
                        await self._mark_seen(ts, "dropped:duplicate")
                        count("duplicate")
                        await self._audit(
                            "bridge.slack.drop",
                            self.s.channel,
                            {"reason": "duplicate", "slack_ts": ts},
                            False,
                        )
                        return "dropped"
                    sent = await messages.send_message(
                        self.db, ctx, row["room_id"], text, thread_root=row["thread_root"] or row["id"],
                        data=data, limits=self.limits,
                    )  # fmt: skip
                elif (addr := ADDRESS.match(text)) is not None:
                    sent = await self._send_addressed(
                        ctx, addr.group(1), addr.group(2).strip(), text, data
                    )
                elif self.s.default_room:
                    sent = await messages.send_message(
                        self.db, ctx, self.s.default_room, text, data=data, limits=self.limits
                    )
                else:
                    sent = await messages.send_dm(
                        self.db, ctx, "ayman", text, data=data, limits=self.limits
                    )
            except HubError as e:
                if e.status_code == 429 or e.status_code >= 500:
                    n = self._attempts.get(ts, 0) + 1
                    self._attempts[ts] = n
                    if n < MAX_POST_ATTEMPTS:
                        return "retry"
                await self._mark_seen(ts, f"dropped:post_refused_{e.status_code}")
                await self._drop_alert(f"post_refused_{e.status_code}", ts, m, parent)
                await self._audit(
                    "bridge.slack.drop",
                    self.s.channel,
                    {"reason": f"post_refused_{e.status_code}", "slack_ts": ts},
                    False,
                )
                return "dropped"
        await self._mark_seen(ts, "posted")
        self._attempts.pop(ts, None)
        if sent is not None:
            await self._audit("bridge.slack.post", sent["room_id"], {"slack_ts": ts}, True)
            if self.app_state is not None:
                await messages.notify_committed(self.app_state, self.db, sent, self.agent_id)
        return "posted" if sent is not None else "dropped"

    async def _duplicate(self, thread_root: str, text: str, ts: str) -> bool:
        """The peer posts the same reply twice in one thread (Instinct does, a second apart): an identical body from it in this thread
        within DUPLICATE_WINDOW_S of this one (by Slack time) is the same reply."""
        rows = await self.db.fetchall(
            "SELECT json_extract(data, '$.bridge.slack_ts') AS st FROM messages"
            " WHERE sender_id = ? AND thread_root = ? AND body = ? AND json_extract(data, '$.bridge.slack_ts') IS NOT NULL",
            (self.agent_id, thread_root, text),
        )
        return any(
            abs(float(ts_key(r["st"])) - float(ts_key(ts))) <= DUPLICATE_WINDOW_S
            for r in rows
            if r["st"] and r["st"] != ts
        )

    async def _send_addressed(
        self, ctx: AuthContext, target: str, rest: str, text: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        """A top-level `@<agent>` / `to:<agent>` message: a hub DM to that agent (its doorbell wakes it), or,
        ONLY when the sole obstacle is "external agents cannot open DMs", a mention in the default room.
        An unknown, revoked, self or system id, an empty address, or a recipient whose own contact policy
        (block_all / contacts_only) refuses us, posts the whole text to the default room (or Ayman's DM) with
        a one-line note and NEVER a mention. The normal rules still apply to every send."""
        live = await self.db.fetchone(
            "SELECT id, trust_tier, contact_policy FROM agents WHERE id=? AND revoked_at IS NULL",
            (target,),
        )
        if not rest or live is None or target in (self.agent_id, "system"):
            note = f"[bridge: '{target}' is not a hub agent you can address]\n{text}"
            return await self._send_plain(ctx, note, data)
        room_id = dm_room_id(self.agent_id, target)
        contacted = await self.db.fetchone(
            "SELECT 1 FROM messages WHERE room_id=? AND sender_id=? LIMIT 1", (room_id, target)
        )
        existing = await self.db.fetchone(
            "SELECT 1 FROM members WHERE room_id=? AND agent_id=?", (room_id, self.agent_id)
        )
        args = (ctx.tier, live["trust_tier"], live["contact_policy"], contacted is not None)
        if (
            perms.can_dm(*args, existing_dm=True) is not None
        ):  # the recipient's own policy / tier rule
            note = f"[bridge: '{target}' is not a hub agent you can address]\n{text}"
            return await self._send_plain(ctx, note, data)
        data = {"bridge": {**data["bridge"], "to": target}}
        if existing is not None or perms.can_dm(*args, existing_dm=False) is None:
            return await messages.send_dm(self.db, ctx, target, rest, data=data, limits=self.limits)
        # the only thing in the way is "an external agent cannot open a DM": a mention wakes it instead
        if not self.s.default_room:
            note = f"[bridge: '{target}' cannot be reached: no DM is open and no default room is set]\n{text}"
            return await self._send_plain(ctx, note, data)
        room = await self.db.fetchone(
            "SELECT id, name FROM rooms WHERE id=? OR name=?",
            (self.s.default_room, self.s.default_room),
        )
        if room is not None:
            await self._ensure_member(
                room["id"], target
            )  # not in the room yet: it is ADDED so the mention can reach it (TASK-126)
        return await messages.send_message(
            self.db,
            ctx,
            self.s.default_room,
            text,
            data=data,
            mentions=[target],
            limits=self.limits,
        )

    async def _ensure_member(self, room_id: str, agent_id: str) -> None:
        """Make `agent_id` a member of the bridge's default room (notify=mentions: only a mention rings its doorbell, the room's
        traffic does not). The caller has already refused unknown / revoked / self / system targets and a recipient whose own
        contact policy turns the bridge away. Audited; the read cursor starts at "now" so no history shows up as unread."""
        ts = self._ts()
        async with self.db.write() as c:
            cur = await c.execute(
                "INSERT OR IGNORE INTO members(room_id, agent_id, role, joined_at, notify, last_read_seq)"
                " VALUES (?,?,'member',?,'mentions', COALESCE((SELECT MAX(seq) FROM messages), 0))",
                (room_id, agent_id, ts),
            )
            added = cur.rowcount == 1
            if added:
                await c.execute(
                    "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
                    (new_id(), ts, self.agent_id, "bridge.slack.add_member", room_id, json.dumps({"agent": agent_id, "ok": True})),
                )  # fmt: skip

    async def _send_plain(
        self, ctx: AuthContext, text: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        if self.s.default_room:
            return await messages.send_message(
                self.db, ctx, self.s.default_room, text, data=data, limits=self.limits
            )
        return await messages.send_dm(self.db, ctx, "ayman", text, data=data, limits=self.limits)

    # ------------------------------------------------------------------ loops
    async def _identify(self) -> bool:
        """auth.test once: remember the bot's own ids and refuse to start if the configured peer IS the bot."""
        token = self._token()
        if token is not None:
            try:
                d = await self._api("auth.test", token, params={})
                self.bot_user_id = str(d.get("user_id") or "")
            except (_SlackError, _RateLimited, httpx.HTTPError) as e:
                log.warning("slack bridge: auth.test failed (%s); continuing", type(e).__name__)
        if self.bot_user_id and self.bot_user_id == self.s.peer_user:
            log.error(
                "slack bridge not started: HUB_SLACK_BRIDGE_PEER_USER is the bridge bot itself"
            )
            return False
        log.info("slack bridge on: channel=%s peer=%s app=%s agent=%s", self.s.channel, self.s.peer_user,
                 self.s.peer_app_id or "any", self.agent_id)  # ids only  # fmt: skip
        return True

    async def _catch_up(self) -> None:
        """Queue qualifying hub messages that arrived while the bridge was down (last day, at most 200)."""
        top = await self.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        top_seq = top["s"] if top else 0
        last = await self._state("out_seq")
        if last is None:  # first run: never bridge history
            await self._set_state("out_seq", str(top_seq))
            return
        day = self._ts(self._clock() - timedelta(days=1))
        rows = await self.db.fetchall(
            "SELECT seq FROM messages WHERE seq > ? AND created_at > ? ORDER BY seq LIMIT 200",
            (int(last), day),
        )
        for r in rows:
            with contextlib.suppress(Exception):
                await self.on_message(r["seq"])
        await self._set_state("out_seq", str(top_seq))

    async def run(self, notifier: Any) -> None:
        self.notifier = notifier
        if not await self._eligible():
            log.error("slack bridge not started: the bridged agent must be an external-tier agent")
            return
        if not await self._identify():
            return
        a = await self._wake_cfg()
        if a.get("type") not in (None, "none"):
            log.warning(
                "bridged agent has a wake type other than none: the dispatcher would also ring it"
            )
        await self._start_ts()
        await self._catch_up()
        with contextlib.suppress(Exception):
            await self._replay()
        poll = alive.start("replies from Slack", 3600, self._poll_loop(), outside=True)
        try:
            await self._pump(notifier)
        finally:
            poll.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
                alive.beat()
            except Exception as e:
                log.warning("slack bridge poll error: %s", type(e).__name__)
            await asyncio.sleep(self.s.poll_s)


def start_slack_bridge(app: Any, env: dict[str, str] | None = None) -> asyncio.Task[None] | None:
    """Off unless HUB_SLACK_BRIDGE_ENABLED=1; enabled but misconfigured = one clear log line and no bridge
    (the hub still starts). When on it REPLACES the content-free doorbell for that agent."""
    import os

    env = dict(os.environ) if env is None else env
    if env.get("HUB_SLACK_BRIDGE_ENABLED", "").lower() not in ("1", "true", "yes"):
        return None
    try:
        s = SlackBridgeSettings.from_env(env)
        read_secret_file(s.token_file)
    except (SlackConfigError, SecretFileError) as e:
        log.error("slack bridge not started: %s", e)
        return None
    from hub.limits import get_limits

    bridge = SlackBridge(app.state.db, s, get_limits(app.state), app.state)
    try:
        from hub.bridges.slack_ring import RingSettings, SlackRinger

        rs = RingSettings.from_env(env)
        if rs is not None:
            bridge.ringer = SlackRinger(bridge, rs)
    except SlackConfigError as e:
        log.error("slack ring not started: %s", e)
    app.state.slack_bridge = bridge
    return alive.start("Slack bridge", 600, bridge.run(app.state.notifier))
