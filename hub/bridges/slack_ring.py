"""The Spectre "ring": one fixed sentence posted with Ayman's Slack web session so Instinct wakes (TASK-036).

Why: Instinct ignores API/app-attributed posts (bot or OAuth tokens) but wakes for a message that carries no
app_id/bot_id, which is what a web-session post is. The bridge already puts the real content in #hub-spectre;
the ring only says "look there". Properties:

  * The text is a fixed sentence plus the ring time and the day's ring counter (so every ring differs).
    No hub content, sender or room is ever added to it.
  * Off unless HUB_SLACK_RING_ENABLED. Only the bridged (external-tier) agent's posts trigger it.
  * Coalesced: at most one ring per HUB_SLACK_RING_MIN_INTERVAL_S, at most HUB_SLACK_RING_MAX_PER_DAY a UTC day,
    skipped when the agent already replied after the post that wanted the ring, held during global pause and
    quiet hours (the bridge's own gate).
  * invalid_auth / not_authed (and friends) stop the ringing, raise ONE #ops system message plus a notifier
    event, and audit it. A restart tries once again.
  * The xoxc token and the `d` cookie live in 0600 files; they are never logged, audited or put in a URL.
    The request goes only to an https `*.slack.com` host (the cookie never leaves Slack).
"""

from __future__ import annotations

import contextlib
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from hub.auth.secretfile import SecretFileError, read_secret_file
from hub.bridges.slack_doorbell import SlackConfigError
from hub.delivery import ring_retry
from hub.messages import system_posts

if TYPE_CHECKING:
    from hub.bridges.slack_bridge import SlackBridge

log = logging.getLogger("hub.bridge.slack_ring")

DEFAULT_NAME = "Spectre"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.-]{0,31}$")
SLACK_TS_RE = re.compile(r"^\d{1,12}\.\d{1,9}$")
MAX_LINKS = 5
RING_SUFFIX = "Please reply in each thread now."


def permalink(host: str, channel: str, ts: str) -> str | None:
    """Slack permalink of a post: https://<workspace>/archives/<channel>/p<ts without the dot>."""
    if not SLACK_TS_RE.match(ts):
        return None
    return f"https://{host}/archives/{channel}/p{ts.replace('.', '')}"


def ring_text(
    at: datetime, number: int, links: tuple[str, ...] = (), total: int = 0, name: str = DEFAULT_NAME
) -> str:
    """Addresses the agent by name, says how many messages wait and links the exact threads (up to MAX_LINKS,
    then "+K more"); the ring time (UTC HH:MM:SS) and the day's counter keep every ring different. Links and a
    count only: no message text, sender or room name is ever added (ADR 0008)."""
    shown = links[:MAX_LINKS]
    n = max(total, len(shown))
    stamp = f"(ring {at.astimezone(UTC):%H:%M:%S} #{number})"
    if not shown:
        return f"{name}, you have new Agent Hub messages to answer in #hub-spectre. {RING_SUFFIX} {stamp}"
    noun = "message" if n == 1 else "messages"
    more = f" +{n - len(shown)} more." if n > len(shown) else ""
    return f"{name}, you have {n} new Agent Hub {noun} to answer: {' '.join(shown)}{more} {RING_SUFFIX} {stamp}"


DEFAULT_URL = "https://agent-teamnetwork.slack.com/api/chat.postMessage"
DEFAULT_CHANNEL = "D0CKYPZGWA2"  # Ayman <-> Instinct DM
AUTH_ERRORS = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "token_revoked",
        "token_expired",
        "account_inactive",
        "no_permission",
    }
)
EXPIRED_TEXT = system_posts.SHARED_TEXT["slack_ring_expired"]
CHANNEL_RE = re.compile(r"^[CGD][A-Z0-9]+$")  # channel, private channel or DM
ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
HTTP_TIMEOUT_S = 15.0
MAX_RETRY_AFTER_S = 3600.0
AUTH_STATUSES = frozenset(
    {301, 302, 401, 403}
)  # a dead session often answers with a login redirect
MAX_FAILURES = 5  # consecutive non-transport failures = the session is treated as expired


@dataclass(frozen=True)
class RingSettings:
    channel: str = DEFAULT_CHANNEL
    token_file: Path = Path("data/secrets/slack_session_token")
    cookie_file: Path = Path("data/secrets/slack_session_cookie")
    url: str = DEFAULT_URL
    min_interval_s: float = 300.0
    max_per_day: int = 48
    name: str = DEFAULT_NAME
    retry_schedule: tuple[
        float, ...
    ] = ()  # RING-RETRY-BACKOFF: seconds after a ring; from_env defaults it on

    @classmethod
    def from_env(cls, env: dict[str, str]) -> RingSettings | None:
        """None = off (the default). Enabled but misconfigured raises SlackConfigError."""
        if env.get("HUB_SLACK_RING_ENABLED", "").lower() not in ("1", "true", "yes"):
            return None
        channel = env.get("HUB_SLACK_RING_CHANNEL", DEFAULT_CHANNEL).strip()
        if not CHANNEL_RE.match(channel):
            raise SlackConfigError("HUB_SLACK_RING_CHANNEL must be a Slack channel/DM id")
        url = env.get("HUB_SLACK_RING_URL", DEFAULT_URL).strip()
        u = urlsplit(url)
        try:
            port = u.port
        except ValueError:
            port = -1
        if (
            u.scheme != "https"
            or not (u.hostname or "").endswith(".slack.com")
            or u.username
            or port not in (None, 443)
        ):
            raise SlackConfigError("HUB_SLACK_RING_URL must be an https *.slack.com URL (port 443)")
        try:
            interval = float(env.get("HUB_SLACK_RING_MIN_INTERVAL_S", "300"))
            per_day = int(env.get("HUB_SLACK_RING_MAX_PER_DAY", "48"))
        except ValueError:
            raise SlackConfigError("HUB_SLACK_RING_* numbers are invalid") from None
        if interval < 30 or per_day < 1:
            raise SlackConfigError("HUB_SLACK_RING_MIN_INTERVAL_S must be >= 30, MAX_PER_DAY >= 1")
        name = env.get("HUB_SLACK_RING_NAME", DEFAULT_NAME).strip()
        if not NAME_RE.match(name):
            raise SlackConfigError("HUB_SLACK_RING_NAME must be a short plain name")
        data_dir = Path(env.get("HUB_DB_PATH", "data/hub.db")).expanduser().parent
        sec = data_dir / "secrets"
        return cls(
            channel, Path(env.get("HUB_SLACK_RING_TOKEN_FILE") or sec / "slack_session_token").expanduser(),
            Path(env.get("HUB_SLACK_RING_COOKIE_FILE") or sec / "slack_session_cookie").expanduser(),
            url, interval, per_day, name, ring_retry.from_env(env),
        )  # fmt: skip


@dataclass
class _Watch:
    """A ring that went out and has not been answered yet: when to ring again (RING-RETRY-BACKOFF)."""

    anchor: float  # epoch of the newest ring that was not a retry
    since: str  # the post time (ISO) the agent has to answer after
    retries: int = 0


class SlackRinger:
    """Driven by the bridge: note_post() after it posts content, tick() once a second from its flush."""

    def __init__(
        self, bridge: SlackBridge, settings: RingSettings, *, http: httpx.AsyncClient | None = None
    ) -> None:
        self.b, self.s, self._http = bridge, settings, http
        self._pending: float | None = None  # epoch of the latest bridged post that wants a ring
        self._loaded = False
        self._stopped = False
        self._hold_until = 0.0
        self._failures = 0
        self._clear_owed = (
            False  # the post succeeded but clearing the persisted flag failed: retry it
        )
        self._watch: _Watch | None = (
            None  # in memory only: a restart forgets the retries, never rings extra
        )

    async def status(self) -> dict[str, Any]:
        """Control Center panel: enabled, last ring, rings today/cap, session state. Never the token/cookie."""
        b = self.b
        last = await b._state("ring_last")
        day = b._clock().strftime("%Y-%m-%d")
        try:
            last_ring = b._ts(datetime.fromtimestamp(float(last), UTC)) if last else None
        except ValueError:
            last_ring = None
        return {
            "enabled": True,
            "channel": self.s.channel,
            "session": "expired" if self._stopped else "active",
            "last_ring": last_ring,
            "rings_today": await self._day_count(day),
            "daily_cap": self.s.max_per_day,
            "pending": self._pending is not None,
            "held": self._hold_until > b._clock().timestamp(),
            "failures": self._failures,
        }

    # ------------------------------------------------------------------ state
    async def note_post(self, epoch: float) -> None:
        self._pending = epoch
        self._loaded = True
        with contextlib.suppress(Exception):
            await self.b._set_state("ring_pending", repr(epoch))

    async def _load(self) -> None:
        self._loaded = True
        with contextlib.suppress(Exception):
            v = await self.b._state("ring_pending")
            if v and self._pending is None:
                self._pending = float(v)

    async def _clear(self) -> None:
        self._pending = None
        try:
            await self.b._set_state("ring_pending", "")
            self._clear_owed = False
        except Exception:  # retried on the next tick: otherwise a restart would ring once more
            self._clear_owed = True

    async def _day_count(self, day: str) -> int:
        v = await self.b._state("ring_day")
        if v and v.split(":")[0] == day:
            return int(v.split(":")[1])
        return 0

    # ------------------------------------------------------------------ the ring
    async def tick(self) -> bool:
        """Ring if one is due. Returns True when a ring was posted."""
        if self._stopped:
            return False
        if not self._loaded:
            await self._load()
        if self._clear_owed:
            await self._clear()
        if (
            await self.b._state("ring_off") == "1" or await self.b.is_switched_off()
        ):  # the console kill switches (ring, or the whole bridge): the pending ring is kept
            return False
        if self._pending is None:
            return await self._retry_tick()
        b = self.b
        now = b._clock().timestamp()
        if now < self._hold_until:
            return False
        if not await b._eligible():
            return False
        since = b._ts(datetime.fromtimestamp(self._pending, UTC))
        if await b.db.fetchone(  # the agent already answered after that post: nothing to wake it for
            "SELECT 1 FROM messages WHERE sender_id=? AND created_at > ? LIMIT 1",
            (b.agent_id, since),
        ):
            await self._clear()
            return False
        if await b._gate() is not None:  # paused / quiet hours: held, rung when the hold ends
            self._hold_until = b._pending.due
            return False
        return await self._ring(now, since, 0)

    async def _retry_tick(self) -> bool:
        """RING-RETRY-BACKOFF: at each offset of the schedule after the newest ring, still unanswered -> ring again."""
        w, b = self._watch, self.b
        if w is None or w.retries >= len(self.s.retry_schedule):
            return False
        now = b._clock().timestamp()
        if now - w.anchor < self.s.retry_schedule[w.retries] or now < self._hold_until:
            return False
        if await b.db.fetchone(  # it answered: the ring worked
            "SELECT 1 FROM messages WHERE sender_id=? AND created_at > ? LIMIT 1",
            (b.agent_id, w.since),
        ):
            self._watch = None
            return False
        if not await b._eligible():
            return False
        if await b._gate() is not None:  # paused / quiet hours
            self._hold_until = b._pending.due
            return False
        return await self._ring(now, w.since, w.retries + 1)

    async def _ring(self, now: float, since: str, retry: int) -> bool:
        """The shared tail of a ring and a retry: the floor, the daily cap (a retry counts), the post."""
        b = self.b
        last = await b._state("ring_last")
        if last and now - float(last) < self.s.min_interval_s:
            self._hold_until = float(last) + self.s.min_interval_s
            return False
        day = b._clock().strftime("%Y-%m-%d")
        n = await self._day_count(day)
        if n >= self.s.max_per_day:
            tomorrow = datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=UTC) + timedelta(days=1)
            self._hold_until = tomorrow.timestamp()
            await self._audit("bridge.slack.ring_suppressed", {"reason": "daily_cap"}, False)
            return False
        try:
            token = read_secret_file(self.s.token_file)
            cookie = read_secret_file(self.s.cookie_file)
        except SecretFileError as e:  # text names the problem, never the path or content
            log.warning("slack ring: %s", e)
            self._hold_until = now + 300
            return False
        # The attempt counts (state first): a post that lands but is not recorded must not ring again.
        await b._set_state("ring_last", repr(now))
        await b._set_state("ring_day", f"{day}:{n + 1}")
        links, total = await self._unanswered_links()
        text = ring_text(b._clock(), n + 1, links, total, self.s.name)
        outcome = await self._post(token, cookie, text)
        if outcome == "ok":
            self._failures = 0
            if retry:
                if self._watch is not None:
                    self._watch.retries = retry
            else:
                await self._clear()
                self._watch = (
                    _Watch(now, since) if self.s.retry_schedule else None
                )  # a newer ring restarts it
            await self._audit("bridge.slack.ring", {"retry": retry} if retry else {}, True)
            return True
        if outcome == "auth":
            await self._expired()
        return False

    async def _unanswered_links(self) -> tuple[tuple[str, ...], int]:
        """Permalinks of the bridged posts the agent has not answered yet (sent after its latest hub message,
        within a day), oldest first, and their total count. Only Slack timestamps are read, never content."""
        b = self.b
        host = urlsplit(self.s.url).hostname or ""
        floor = b._ts(b._clock() - timedelta(hours=24))
        last = await b.db.fetchone(
            "SELECT MAX(created_at) AS t FROM messages WHERE sender_id=?", (b.agent_id,)
        )
        since = max(floor, (last["t"] if last and last["t"] else ""))
        rows = await b.db.fetchall(
            "SELECT slack_ts FROM slack_out WHERE state='sent' AND slack_ts IS NOT NULL AND agent_id=?"
            " AND sent_at > ? ORDER BY seq",
            (b.agent_id, since),
        )
        links = [u for r in rows if (u := permalink(host, b.s.channel, r["slack_ts"])) is not None]
        return tuple(dict.fromkeys(links)), len(set(links))

    async def _post(self, token: str, cookie: str, text: str) -> str:
        """'ok' | 'auth' (session dead) | 'retry'."""
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            r = await client.post(
                self.s.url,
                data={"token": token, "channel": self.s.channel, "text": text},
                headers={"Cookie": f"d={cookie}"},
                timeout=HTTP_TIMEOUT_S,
            )
        except httpx.HTTPError as e:
            log.warning("slack ring failed: %s", type(e).__name__)
            self._failures += 1
            return "retry"
        finally:
            if self._http is None:
                await client.aclose()
        now = self.b._clock().timestamp()
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("Retry-After", "60"))
            except ValueError:
                wait = 60.0
            self._hold_until = now + max(1.0, min(wait, MAX_RETRY_AFTER_S))
            return "retry"
        if r.status_code in AUTH_STATUSES:
            return "auth"
        try:
            data = r.json() if r.status_code == 200 else {}
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("ok") is True:
            return "ok"
        code = data.get("error") if isinstance(data, dict) else None
        code = (
            code if isinstance(code, str) and ERROR_CODE_RE.match(code) else f"http_{r.status_code}"
        )
        if code in AUTH_ERRORS:
            return "auth"
        self._failures += 1
        if self._failures >= MAX_FAILURES:  # HTML/odd replies forever = a dead session, not a blip
            return "auth"
        self._hold_until = now + min(3600.0, 60.0 * 2 ** min(self._failures, 6))
        log.warning("slack ring refused: %s", code)  # Slack's short code only
        await self._audit("bridge.slack.ring_failed", {"reason": code}, False)
        return "retry"

    # ------------------------------------------------------------------ alerts
    async def _audit(self, action: str, detail: dict[str, Any], ok: bool) -> None:
        with contextlib.suppress(Exception):
            await self.b._audit(action, self.s.channel, detail, ok)

    async def _expired(self) -> None:
        """Stop ringing; ONE #ops system message (constant text) and one notifier event."""
        self._stopped = True
        log.error(
            "slack ring stopped: the Slack session is no longer valid (refresh it, then restart)"
        )
        await self._audit("bridge.slack.ring_auth_expired", {}, False)
        seq = None
        with contextlib.suppress(Exception):
            async with self.b.db.write() as c:
                seq = await system_posts.insert_shared(c, "slack_ring_expired", at=self.b._ts())
        n = self.b.notifier
        if n is not None and seq is not None:
            with contextlib.suppress(Exception):
                await n.publish("room-ops", seq, [])
