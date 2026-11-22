"""Email bridge for Spectre (Instinct), docs/40 + docs/20 §8, ADR 0008.

Outbound: when the bridged agent (default `spectre`, external tier) has a DM/mention/notify=all
message it is not listening for, send ONE doorbell email (coalesced, capped) to the ALLOWLISTED
address only: subject `[HUB] from:<sender id> room:<room> id:<message id>`, content-free body.
Inbound: poll the hub mailbox; accept a reply only if it is from the allowlisted address AND Gmail
says DKIM (aligned) and SPF/DMARC passed; map it back through the id in the subject to a doorbell
we actually sent; strip quoted history and signature; post it as the bridged agent (external tier,
so every normal posting rule, rate limit and the untrusted flag apply). Everything dropped is
audited with a reason code and no content.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parseaddr
from typing import Any

from hub.auth.deps import AuthContext
from hub.bridges import mailtext
from hub.bridges.gmail import GmailClient
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.migrate import SEED_ROOMS
from hub.db.util import new_id
from hub.delivery.wake import quiet_state
from hub.limits import Limits
from hub.messages import service as messages
from hub.rooms.errors import HubError

log = logging.getLogger("hub.bridge.email")
SYSTEM_ROOMS = frozenset(n for n, _, _ in SEED_ROOMS)
SEEN_RETENTION_DAYS = 30
MAX_POST_ATTEMPTS = 10


@dataclass(frozen=True)
class EmailSettings:
    agent_id: str = "spectre"
    allowed_address: str = ""  # Spectre's address; the ONLY recipient and the ONLY accepted sender
    hub_address: str = ""  # the hub mailbox (From of doorbells)
    poll_s: float = 60.0
    min_interval_s: float = 60.0
    max_per_hour: int = 30
    max_reply_age_s: float = 3 * 86400  # a reply must come within this long after its doorbell
    max_replies_per_doorbell: int = 3
    query_days: int = 7

    @classmethod
    def from_env(cls, env: dict[str, str]) -> EmailSettings:
        return cls(
            agent_id=env.get("HUB_EMAIL_AGENT", "spectre"),
            allowed_address=env.get("HUB_EMAIL_ALLOWED_ADDRESS", "").strip().lower(),
            hub_address=env.get("HUB_EMAIL_HUB_ADDRESS", "").strip().lower(),
            poll_s=float(env.get("HUB_EMAIL_POLL_S", "60")),
            min_interval_s=float(env.get("HUB_EMAIL_MIN_INTERVAL_S", "60")),
            max_per_hour=int(env.get("HUB_EMAIL_MAX_PER_HOUR", "30")),
            max_reply_age_s=float(env.get("HUB_EMAIL_MAX_REPLY_AGE_S", str(3 * 86400))),
            max_replies_per_doorbell=int(env.get("HUB_EMAIL_MAX_REPLIES", "3")),
        )


@dataclass
class _Pending:
    count: int = 0
    last_message_id: str = ""
    last_sender: str = ""
    last_room_id: str = ""
    last_label: str = ""
    due: float = 0.0
    rooms: Counter[str] = field(default_factory=Counter)


class EmailBridge:
    def __init__(
        self,
        db: Database,
        gmail: GmailClient,
        settings: EmailSettings,
        limits: Limits,
        app_state: Any = None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.db, self.gmail, self.s, self.limits = db, gmail, settings, limits
        self.app_state, self._clock = app_state, clock
        self._pending = _Pending()
        self._last_sent: float | None = None
        self._last_seq = 0
        self._attempts: dict[str, int] = {}
        self.notifier: Any = None

    def _ts(self, dt: datetime | None = None) -> str:
        return (dt or self._clock()).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    # ------------------------------------------------------------------ outbound
    async def on_message(self, seq: int) -> None:
        if not self.s.allowed_address:
            return
        row = await self.db.fetchone(
            "SELECT m.id, m.sender_id, m.mentions, m.room_id, r.kind AS rkind, r.name AS rname"
            " FROM messages m JOIN rooms r ON r.id = m.room_id WHERE m.seq = ?",
            (seq,),
        )
        if row is None or row["sender_id"] == self.s.agent_id:
            return
        mem = await self.db.fetchone(
            "SELECT mem.notify FROM members mem JOIN agents a ON a.id = mem.agent_id"
            " WHERE mem.room_id = ? AND mem.agent_id = ? AND a.revoked_at IS NULL",
            (row["room_id"], self.s.agent_id),
        )
        if mem is None or mem["notify"] == "none":
            return
        try:
            mentions = set(json.loads(row["mentions"]) if row["mentions"] else [])
        except ValueError:
            mentions = set()
        if not (row["rkind"] == "dm" or self.s.agent_id in mentions or mem["notify"] == "all"):
            return
        p = self._pending
        first = p.count == 0
        p.count += 1
        p.last_message_id, p.last_sender, p.last_room_id = (
            row["id"],
            row["sender_id"],
            row["room_id"],
        )
        p.last_label = mailtext.room_label(row["room_id"], row["rkind"], row["rname"], SYSTEM_ROOMS)
        if first:
            now = self._clock().timestamp()
            interval = float((await self._wake_cfg()).get("min_interval_s", self.s.min_interval_s))
            p.due = now if self._last_sent is None else max(now, self._last_sent + interval)
        await self.flush()

    async def flush(self) -> bool:
        """Send the coalesced doorbell if it is due, not capped and the hub is not paused."""
        p = self._pending
        if p.count == 0 or p.due > self._clock().timestamp():
            return False
        if await Limits.is_paused(self.db):
            p.due = self._clock().timestamp() + 60  # the pause also stops outbound mail
            return False
        quiet, ends = quiet_state((await self._wake_cfg()).get("quiet_hours"), self._clock(), "UTC")
        if quiet and ends is not None:
            p.due = ends.timestamp()  # hold: one coalesced doorbell when quiet hours end
            return False
        since = self._ts(self._clock() - timedelta(hours=1))
        rows = await self.db.fetchall(
            "SELECT at FROM wake_log WHERE agent_id = ? AND type = 'email' AND at > ? AND ok = 1 ORDER BY at",
            (self.s.agent_id, since),
        )
        if len(rows) >= self.s.max_per_hour:
            p.due = self._clock().timestamp() + 300
            return False
        msg = mailtext.build_doorbell(
            from_addr=self.s.hub_address or "hub@invalid",
            to_addr=self.s.allowed_address,
            sender_id=p.last_sender,
            room_label_=p.last_label,
            message_id=p.last_message_id,
            count=p.count,
        )
        text = f"{p.count} new, id {p.last_message_id}"
        wid = new_id()
        ok, err, gid, tid = False, None, None, None
        try:
            gid, tid = await self.gmail.send(msg.as_bytes())
            ok = True
        except Exception as e:  # never log the message; the class name is enough
            err = f"send_failed_{type(e).__name__}"[:40]
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO wake_log(id, agent_id, type, reason, at, ok, error) VALUES (?,?,?,?,?,?,?)",
                (wid, self.s.agent_id, "email", text, self._ts(), int(ok), err),
            )
            if ok:
                await c.execute(
                    "INSERT OR REPLACE INTO email_out(message_id, room_id, agent_id, gmail_id,"
                    " gmail_thread_id, sent_at) VALUES (?,?,?,?,?,?)",
                    (p.last_message_id, p.last_room_id, self.s.agent_id, gid, tid, self._ts()),
                )
        self._pending = _Pending()
        if ok:
            self._last_sent = self._clock().timestamp()
        return ok

    async def _wake_cfg(self) -> dict[str, Any]:
        """The bridged agent's `wake` JSON, used ONLY for quiet_hours / min_interval_s. Its type is
        `none` (the hub dispatcher must not also ring it); anything else is warned about at start."""
        a = await self.db.fetchone("SELECT wake FROM agents WHERE id = ?", (self.s.agent_id,))
        try:
            return json.loads(a["wake"]) if a and a["wake"] else {}
        except ValueError:
            return {}

    # ------------------------------------------------------------------ inbound
    async def _drop(self, gmail_id: str, reason: str, rfc_id: str | None = None) -> None:
        async with self.db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO email_seen(gmail_id, at, outcome, rfc_message_id) VALUES (?,?,?,?)",
                (gmail_id, self._ts(), f"dropped:{reason}", rfc_id),
            )
            await audit(
                c, self.s.agent_id, "bridge.email.drop", gmail_id, {"reason": reason}, ok=False
            )  # a reason code and a Gmail id: never the sender header or any content

    async def _ctx(self) -> AuthContext | None:
        a = await self.db.fetchone(
            "SELECT id, kind, trust_tier, lifecycle, parent_id, scopes FROM agents"
            " WHERE id = ? AND revoked_at IS NULL",
            (self.s.agent_id,),
        )
        if a is None:
            return None
        return AuthContext(
            a["id"], a["kind"], a["trust_tier"], a["lifecycle"], a["parent_id"],
            frozenset(json.loads(a["scopes"])), "email-bridge",
        )  # fmt: skip

    async def poll_once(self) -> int:
        """Process new inbound mail; returns how many replies were posted."""
        if not self.s.allowed_address:
            return 0
        ctx = await self._ctx()
        if ctx is None:
            return 0
        window = self._ts(self._clock() - timedelta(seconds=self.s.max_reply_age_s))
        async with (
            self.db.write() as c
        ):  # doorbells older than the reply window can never be answered
            await c.execute("DELETE FROM email_out WHERE sent_at < ?", (window,))
        query = f"from:{self.s.allowed_address} newer_than:{self.s.query_days}d"
        ids = await self.gmail.list_ids(query, 50)
        fresh = []
        for gid in ids:
            if (
                await self.db.fetchone("SELECT 1 FROM email_seen WHERE gmail_id = ?", (gid,))
                is None
            ):
                fresh.append(await self.gmail.get(gid))
        fresh.sort(key=lambda m: m.internal_date_ms)
        posted = 0
        for m in fresh:
            posted += await self._handle(ctx, m)
        cutoff = self._ts(self._clock() - timedelta(days=SEEN_RETENTION_DAYS))
        async with self.db.write() as c:
            await c.execute("DELETE FROM email_seen WHERE at < ?", (cutoff,))
        return posted

    async def _handle(self, ctx: AuthContext, m: Any) -> int:
        # 1. who sent it (the From header alone proves nothing)
        v = mailtext.verify_sender(m, self.s.allowed_address)
        if not v.ok:
            await self._drop(m.id, v.reason)
            return 0
        if parseaddr((m.header("From") or [""])[0])[1].lower() == self.s.hub_address:
            await self._drop(m.id, "own_mail")
            return 0
        if not mailtext.date_skew_ok(m):
            await self._drop(m.id, "date_skew")  # an old (replayed) or forged Date
            return 0
        # 2. replay: the same RFC Message-ID can only ever be used once
        rfc = (m.header("Message-ID") or [""])[0].strip()
        if not rfc or len(rfc) > 998:
            await self._drop(m.id, "no_message_id")
            return 0
        if await self.db.fetchone("SELECT 1 FROM email_seen WHERE rfc_message_id = ?", (rfc,)):
            await self._drop(m.id, "duplicate_message_id")
            return 0
        # 3. which doorbell it answers: one we sent, that this mail is newer than, still in the window,
        #    and not already answered too often
        subject = (m.header("Subject") or [""])[0]
        tid = mailtext.thread_id_from_subject(subject)
        out = (
            await self.db.fetchone(
                "SELECT room_id, message_id, sent_at, replies FROM email_out"
                " WHERE message_id = ? AND agent_id = ?",
                (tid, self.s.agent_id),
            )
            if tid
            else None
        )
        if out is None:
            await self._drop(m.id, "no_matching_doorbell", rfc)
            return 0
        sent_ts = datetime.fromisoformat(out["sent_at"].replace("Z", "+00:00")).timestamp()
        mail_ts = m.internal_date_ms / 1000
        if mail_ts <= sent_ts:
            await self._drop(m.id, "reply_older_than_doorbell", rfc)
            return 0
        if mail_ts - sent_ts > self.s.max_reply_age_s:
            await self._drop(m.id, "doorbell_expired", rfc)
            return 0
        if out["replies"] >= self.s.max_replies_per_doorbell:
            await self._drop(m.id, "reply_cap_reached", rfc)
            return 0
        # 4. what it says
        body = mailtext.clean_body(m.text, m.html)
        if not body:
            await self._drop(m.id, "empty_after_cleaning", rfc)
            return 0
        # 5. post as the bridged (external) agent (all posting rules and limits apply), idempotently:
        #    a crash between the post and the bookkeeping must not post the same mail twice
        already = await self.db.fetchone(
            "SELECT 1 FROM messages WHERE sender_id = ? AND json_extract(data, '$.bridge.gmail_id') = ?",
            (self.s.agent_id, m.id),
        )
        sent = None
        if already is None:
            try:
                sent = await messages.send_message(
                    self.db, ctx, out["room_id"], body, thread_root=out["message_id"],
                    data={"bridge": {"via": "email", "gmail_id": m.id}}, limits=self.limits,
                )  # fmt: skip
            except HubError as e:
                if (
                    e.status_code == 429 or e.status_code >= 500
                ):  # transient: retry on the next poll
                    n = self._attempts.get(m.id, 0) + 1
                    self._attempts[m.id] = n
                    if n < MAX_POST_ATTEMPTS:
                        return 0
                await self._drop(m.id, f"post_refused_{e.status_code}", rfc)
                return 0
        async with self.db.write() as c:
            await c.execute(
                "INSERT OR IGNORE INTO email_seen(gmail_id, at, outcome, rfc_message_id) VALUES (?,?,?,?)",
                (m.id, self._ts(), "posted", rfc),
            )
            if sent is not None:
                await c.execute(
                    "UPDATE email_out SET replies = replies + 1 WHERE message_id = ?",
                    (out["message_id"],),
                )
                await audit(
                    c, self.s.agent_id, "bridge.email.post", out["room_id"], {"gmail_id": m.id}
                )
        self._attempts.pop(m.id, None)
        if sent is not None and self.app_state is not None:
            await messages.notify_committed(self.app_state, self.db, sent, self.s.agent_id)
        return 1 if sent is not None else 0

    async def _alert_ops(self, key: str, text: str) -> None:
        """A system message in #ops (once per 6 h per key); `text` is a constant, never mail content."""
        since = self._ts(self._clock() - timedelta(hours=6))
        if await self.db.fetchone(
            "SELECT 1 FROM messages WHERE room_id='room-ops' AND kind='system'"
            " AND json_extract(data, '$.alert') = ? AND created_at > ?",
            (key, since),
        ):
            return
        seq = None
        async with self.db.write() as c:
            cur = await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, kind, body, data, created_at)"
                " VALUES (?, 'room-ops', 'system', 'system', ?, ?, ?)",
                (new_id(), text, json.dumps({"alert": key}), self._ts()),
            )
            seq = cur.lastrowid
        if self.notifier is not None and seq is not None:
            with contextlib.suppress(Exception):
                await self.notifier.publish("room-ops", seq, [])

    # ------------------------------------------------------------------ loops
    async def run(self, notifier: Any) -> None:
        self.notifier = notifier
        a = await self._wake_cfg()
        if a.get("type") not in (None, "none"):
            log.warning(
                "bridged agent has a wake type other than none: the dispatcher would also ring it"
            )
        top = await self.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        self._last_seq = top["s"] if top else 0  # never email about history
        tap = notifier.tap(maxsize=5000)
        poll = asyncio.create_task(self._poll_loop())
        try:
            while True:
                try:
                    _t, data = await asyncio.wait_for(tap.queue.get(), 1.0)
                    seq = int(data["seq"])
                    if seq > self._last_seq:
                        self._last_seq = seq
                        with contextlib.suppress(Exception):
                            await self.on_message(seq)
                except TimeoutError:
                    pass
                with contextlib.suppress(Exception):
                    await self.flush()
        finally:
            poll.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await poll
            notifier.untap(tap)

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception as e:
                log.warning("email poll failed", extra={"error": type(e).__name__})
                if "invalid_grant" in str(e) or type(e).__name__ == "RefreshError":
                    # the Gmail refresh token is dead (7-day expiry of a Testing-mode OAuth app, or revoked)
                    await self._alert_ops(
                        "email_bridge_auth",
                        "Email bridge: Gmail credentials were rejected (invalid_grant). Re-run "
                        "`python -m hub.bridges.gmail_auth`; see docs/runbooks/email-bridge.md.",
                    )
            await asyncio.sleep(self.s.poll_s)
