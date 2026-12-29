"""Slack doorbell for Spectre (TASK-029, ADR 0008): a content-free ping, outbound only.

When the bridged agent (default `spectre`) has a DM / mention / notify=all message it is not
listening for, post ONE coalesced Slack message (Web API chat.postMessage, httpx) to ONE configured
channel. The text is a fixed string: no sender, room, message id, count or body ever leaves the hub.
Nothing is read from Slack (no Socket Mode, no events, no inbound path).

The trigger, coalescing, quiet-hours and global-pause logic is shared with the email bridge
(hub/bridges/doorbell.py). Here: the daily cap, the Slack call, error handling with backoff (never a
retry storm) and audit rows `slack_doorbell_sent` / `slack_doorbell_suppressed` (reason only).
The bot token is read from a 0600 file at send time and never logged, audited or put in an error."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from hub import alive
from hub.auth.secretfile import SecretFileError, read_secret_file
from hub.bridges.doorbell import DoorbellCore
from hub.db.conn import Database
from hub.db.util import new_id
from hub.limits import Limits

log = logging.getLogger("hub.bridge.slack")

API_URL = "https://slack.com/api/chat.postMessage"
DOORBELL_TEXT = "New hub messages are waiting for you. Read them with the hub's read_inbox tool."
CHANNEL_RE = re.compile(r"^[CG][A-Z0-9]+$")
USER_RE = re.compile(r"^[UW][A-Z0-9]+$")
ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
HTTP_TIMEOUT_S = 10.0
BACKOFF_BASE_S = 60.0
BACKOFF_MAX_S = 3600.0
MAX_FAILURES = 6  # consecutive failed sends, then the pending ring is dropped (audited)
MAX_RETRY_AFTER_S = 3600.0


class SlackConfigError(Exception):
    """Enabled but misconfigured: the doorbell stays off, the hub still starts."""


@dataclass(frozen=True)
class SlackSettings:
    agent_id: str
    channel: str
    token_file: Path
    mention: str = ""
    min_interval_s: float = 300.0
    max_per_day: int = 24

    @classmethod
    def from_env(cls, env: dict[str, str]) -> SlackSettings:
        """Validate the environment; raises SlackConfigError (a clear message, no secrets)."""
        channel = env.get("HUB_SLACK_DOORBELL_CHANNEL", "").strip()
        if not CHANNEL_RE.match(channel):
            raise SlackConfigError("HUB_SLACK_DOORBELL_CHANNEL must be a channel id like C0123ABCD")
        mention = env.get("HUB_SLACK_DOORBELL_MENTION", "").strip()
        if mention and not USER_RE.match(mention):
            raise SlackConfigError(
                "HUB_SLACK_DOORBELL_MENTION must be a Slack user id like U0123ABCD"
            )
        try:
            interval = float(env.get("HUB_SLACK_DOORBELL_MIN_INTERVAL_S", "300"))
            per_day = int(env.get("HUB_SLACK_DOORBELL_MAX_PER_DAY", "24"))
        except ValueError:
            raise SlackConfigError(
                "HUB_SLACK_DOORBELL_MIN_INTERVAL_S / MAX_PER_DAY must be numbers"
            ) from None
        if interval < 0 or per_day < 1:
            raise SlackConfigError(
                "HUB_SLACK_DOORBELL_MIN_INTERVAL_S must be >= 0 and MAX_PER_DAY >= 1"
            )
        data_dir = Path(env.get("HUB_DB_PATH", "data/hub.db")).expanduser().parent
        token = env.get("HUB_SLACK_BOT_TOKEN_FILE") or str(data_dir / "secrets" / "slack_bot_token")
        agent = env.get("HUB_SLACK_DOORBELL_AGENT", "spectre").strip() or "spectre"
        return cls(agent, channel, Path(token).expanduser(), mention, interval, per_day)


class SlackDoorbell(DoorbellCore):
    def __init__(
        self,
        db: Database,
        settings: SlackSettings,
        limits: Limits,
        *,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        super().__init__(db, limits, clock=clock)
        self.s = settings
        self.agent_id, self.min_interval_s = settings.agent_id, settings.min_interval_s
        self._http = http
        self._failures = 0
        self._audited: str | None = None  # last suppression reason audited for this pending ring
        self._sent_mem: list[float] = []  # send times (epoch s) kept in memory: the cap must hold
        # even when the audit table cannot be written

    # ------------------------------------------------------------------ trigger
    async def on_message(self, seq: int) -> None:
        row = await self._triage(seq)
        if row is None:
            return
        await self._accumulate(row)
        await self.flush()

    def _text(self) -> str:
        # fixed string; the optional mention is a configured Slack user id, never message data
        return f"<@{self.s.mention}> {DOORBELL_TEXT}" if self.s.mention else DOORBELL_TEXT

    async def _audit(self, action: str, detail: dict[str, Any], ok: bool) -> None:
        """One append-only audit row stamped with this bridge's clock (the daily cap counts them, so
        it survives a hub restart). Reason codes only: never content, never the token."""
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO audit_log(id, at, agent_id, action, target, detail) VALUES (?,?,?,?,?,?)",
                (new_id(), self._ts(), self.s.agent_id, action, self.s.channel,
                 json.dumps({**detail, "ok": ok})),
            )  # fmt: skip

    async def _suppress(self, reason: str) -> None:
        """Audit WHY a due ring is not going out, once per reason per pending ring (no spam)."""
        if self._audited == reason:
            return
        self._audited = reason
        try:
            await self._audit("slack_doorbell_suppressed", {"reason": reason}, False)
        except Exception as e:  # best effort: a dead audit table must not stop the hold logic
            log.warning("slack doorbell suppression not audited: %s", type(e).__name__)

    async def _sent_last_day(self) -> list[float]:
        """Send times (epoch s) in the last 24 h: the audit log (survives a restart) or this
        process's own list, whichever counts more, so a dead audit table cannot lift the cap."""
        now = self._clock()
        since = self._ts(now - timedelta(days=1))
        rows = await self.db.fetchall(
            "SELECT at FROM audit_log WHERE action = 'slack_doorbell_sent' AND agent_id = ?"
            " AND at > ? ORDER BY at",
            (self.s.agent_id, since),
        )
        audited = [datetime.fromisoformat(r["at"].replace("Z", "+00:00")).timestamp() for r in rows]
        cutoff = (now - timedelta(days=1)).timestamp()
        self._sent_mem = [t for t in self._sent_mem if t > cutoff]
        return audited if len(audited) >= len(self._sent_mem) else list(self._sent_mem)

    # ------------------------------------------------------------------ send
    async def flush(self) -> bool:
        p = self._pending
        now = self._clock().timestamp()
        if p.count == 0 or p.due > now:
            return False
        if (why := await self._gate()) is not None:
            await self._suppress(why)
            return False
        sent = await self._sent_last_day()
        if len(sent) >= self.s.max_per_day:
            p.due = max(now + 60, min(sent) + 86400)
            await self._suppress("cap")
            return False
        try:
            token = read_secret_file(self.s.token_file)
        except SecretFileError as e:  # str(e) never carries the path or content
            return await self._failed("token_file", str(e), now)
        try:
            retry_after, error = await self._post(token)
        except Exception as e:  # network error: the class name only
            return await self._failed("network", type(e).__name__, now)
        if retry_after is not None:
            p.due = now + retry_after  # keep the pending ring; Slack said when to come back
            await self._suppress("rate_limited")
            return False
        if error is not None:
            return await self._failed(f"slack_{error}", error, now)
        # The message is out: settle the in-memory state FIRST, so that nothing below (a failing audit
        # write) can leave the ring pending and re-send it every second.
        self._pending = type(p)()
        self._last_sent, self._failures, self._audited = now, 0, None
        self._sent_mem.append(now)
        try:
            await self._audit("slack_doorbell_sent", {}, True)
        except Exception as e:  # the audit is best effort here; the cap also counts _sent_mem
            log.warning("slack doorbell sent but not audited: %s", type(e).__name__)
        return True

    async def _failed(self, reason: str, detail: str, now: float) -> bool:
        """Back off (60 s, 120 s, ... max 1 h). Keep the pending ring, but give up after
        MAX_FAILURES in a row so a dead token never loops forever."""
        self._failures += 1
        log.warning("slack doorbell not sent: %s", detail)
        await self._suppress(reason)
        if self._failures >= MAX_FAILURES:
            self._pending = type(self._pending)()
            self._failures, self._audited = 0, None
            await self._audit(
                "slack_doorbell_suppressed", {"reason": "gave_up", "last": reason}, False
            )
            return False
        self._pending.due = now + min(BACKOFF_MAX_S, BACKOFF_BASE_S * 2 ** (self._failures - 1))
        return False

    async def _post(self, token: str) -> tuple[float | None, str | None]:
        """POST chat.postMessage. Returns (retry_after_s, None) on 429, (None, error_code) on
        ok:false / a non-200, (None, None) on success. Raises on network errors."""
        body = {
            "channel": self.s.channel,
            "text": self._text(),
            "unfurl_links": False,
            "unfurl_media": False,
        }
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            r = await client.post(
                API_URL,
                json=body,
                headers={"Authorization": f"Bearer {token}"},
                timeout=HTTP_TIMEOUT_S,
            )
        finally:
            if self._http is None:
                await client.aclose()
        if r.status_code == 429:
            try:
                wait = float(r.headers.get("Retry-After", "30"))
            except ValueError:
                wait = 30.0
            return max(1.0, min(wait, MAX_RETRY_AFTER_S)), None
        if r.status_code != 200:
            return None, f"http_{r.status_code}"
        try:
            data = r.json()
        except ValueError:
            return None, "bad_response"
        if isinstance(data, dict) and data.get("ok") is True:
            return None, None
        code = data.get("error") if isinstance(data, dict) else None
        return None, code if isinstance(code, str) and ERROR_CODE_RE.match(code) else "unknown"

    async def run(self, notifier: Any) -> None:
        a = await self._wake_cfg()
        if a.get("type") not in (None, "none"):
            log.warning(
                "bridged agent has a wake type other than none: the dispatcher would also ring it"
            )
        await self._pump(notifier)


def start_slack_doorbell(app: Any, env: dict[str, str] | None = None) -> asyncio.Task[None] | None:
    """Start from the hub lifespan. Off unless HUB_SLACK_DOORBELL_ENABLED=1; enabled but
    misconfigured = one clear log line and no doorbell (the hub still starts)."""
    import os

    env = dict(os.environ) if env is None else env
    if env.get("HUB_SLACK_DOORBELL_ENABLED", "").lower() not in ("1", "true", "yes"):
        return None
    try:
        s = SlackSettings.from_env(env)
        read_secret_file(s.token_file)  # 0600, ours, not a symlink, non-empty (value discarded)
    except (SlackConfigError, SecretFileError) as e:
        log.error("slack doorbell not started: %s", e)
        return None
    from hub.limits import get_limits

    bell = SlackDoorbell(app.state.db, s, get_limits(app.state))
    app.state.slack_doorbell = bell
    return alive.start("Slack doorbell", 600, bell.run(app.state.notifier))
