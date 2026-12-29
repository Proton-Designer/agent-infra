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
  github_comment   (TASK-124) ONE comment on a GitHub pull request, `target = {repo: "owner/name", pr: N[, name]}`: how an agent that
                   cannot be pushed to (claude.ai Duet) is rung, because a Duet session subscribed to that PR is woken by its comments.
                   The text is `hub: N new message(s) for <name> - from <sender ids> in <room labels>. Read your hub inbox.` (ids and
                   room labels, never content). At most one comment per 5 minutes per agent (later wakes fold into the next one). The
                   token is `gh auth token` (the Mini's gh login), else the Keychain item `agent-hub-github`; never logged. A failure (no token, 4xx/5xx) is logged AND posted to
                   #ops with the reason. Lapse detection: if the agent has not read after a ring for 20 minutes (no cursor advance, no
                   heartbeat), ONE #ops alert says its doorbell may have lapsed; it resets when the agent reads. ADMIN-configured only,
                   also for public-tier agents (this is the only wake type a public-tier agent may have besides `none`).
                   DUET-LABEL-RING: the target may add `first_ring_label: {pr: N, label: "x"}` (same repo) and `label_mode: "on"|"off"`
                   (absent = off). While on, a new message's ring removes and adds that label instead of commenting; retries and
                   reminders stay comments on `pr`, and a label call that fails posts the comment for that ring at once. A label
                   ring counts toward the floor and the hourly cap like a comment; the label and its events carry nothing else.
  webhook          (MUSE-HUB) ONE JSON POST to an https URL, `target = {url, token_item}`: how an agent that builds its own MCP client
                   (Meta Muse) is rung with no polling. Body is the fixed text {"message": "You have new mail on the Agent Hub. Read
                   your hub inbox."} (no content, no ids); header `Authorization: Bearer <secret>`, the secret a Keychain item on
                   HUB_WAKE_SECRET_ITEMS (never env or logs); URL host on HUB_WAKE_HTTP_HOSTS. At most one POST per 30 s per agent
                   while mail is unread. Failures are logged and told to the owner like github_comment; the same lapse reminder and
                   alert. ADMIN-configured only; allowed for external-tier agents (and public ones, like github_comment).
  email | sms | slack   accepted in configuration, not implemented yet: logged as unsupported

`NtfyPush` is the other half of the owner's ntfy wake: the same topic, for the notices of the one sender (hub/items/sender.py), which
carry a text and may be scheduled. This file holds the hub's only ntfy client.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from hub.agents.label import owner_label
from hub.auth.audit import audit
from hub.db.conn import Database, ReadStalled
from hub.db.migrate import SEED_ROOMS
from hub.db.util import new_id
from hub.db.util import now as utc_now
from hub.delivery import (
    addressed,
    email_ring,
    hook_presence,
    notices,
    quota,
    reminders,
    ring_retry,
    unread,
)
from hub.delivery.notify import Notifier
from hub.items.push import PushError, Unreachable
from hub.limits.manager import Limits
from hub.messages import attention, system_posts
from hub.rules import service as rules

log = logging.getLogger("hub.wake")

WAKE_TYPES = (
    "connected",
    "channel",
    "stop_hook",
    "resume",
    "tmux",
    "codex",
    "routine",
    "ntfy",
    "email",
    "sms",
    "slack",
    "github_comment",
    "webhook",
    "none",
)
NOOP_TYPES = frozenset({"connected", "channel", "stop_hook", "none"})
NODE_TYPES = frozenset({"resume", "tmux", "codex"})
# W2-3: wake a Codex session through its app-server on the machine's loopback. Off unless set; admin-configured only
CODEX_ON = os.environ.get("HUB_CODEX_APPSERVER", "") in ("1", "true", "on")
_THREAD = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CODEX_AUTH_REJECTED = "codex_auth_rejected"  # hub_node/codex.py says it
HTTP_TYPES = frozenset({"routine", "ntfy"})
UNSUPPORTED_TYPES = frozenset({"sms", "slack"})
EMAIL_TYPES = frozenset({"email"})
GITHUB_TYPES = frozenset({"github_comment"})
WEBHOOK_TYPES = frozenset({"webhook"})
# these never read live between calls, so a recent heartbeat does not hold back what is addressed to them (a DM, an @mention);
# Ayman keeps the hold: he is a person looking at his console, not a cloud agent
NEVER_LIVE_TYPES = HTTP_TYPES | EMAIL_TYPES | GITHUB_TYPES
WEBHOOK_MIN_INTERVAL_S = 30  # floor between POSTs per agent; later wakes fold into the next one
WEBHOOK_BODY = {
    "message": "You have new mail on the Agent Hub. Read your hub inbox."
}  # the ENTIRE body, always
GITHUB_TOKEN_ITEM = "agent-hub-github"  # Keychain item (account `mini`); never in env files or logs
GITHUB_MIN_INTERVAL_S = (
    60  # floor between PR comments per agent; the wake's own min_interval_s (Duet: 60) can raise it
)
RETRY = "retry"  # the wake_log reason of a RING-RETRY ring is `retry N`
LAPSE_AFTER_S = 20 * 60  # no read this long after a ring -> one #ops alert
_REPO = re.compile(r"^[A-Za-z0-9._-]{1,100}/[A-Za-z0-9._-]{1,100}$")
_NAME = re.compile(r"^[A-Za-z0-9 ._-]{1,40}$")
_AGENT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_GH_LABEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,49}$")

DEFAULT_INTERVAL_S = 60
MIN_INTERVAL_S = 10
MAX_INTERVAL_S = 86_400
MAX_PER_HOUR = 30
WAKE_PENDING = ring_retry.PENDING  # wake_log.error of a dispatched node wake until its result arrives (ops.services mirrors it; tested)
LIVE_GRACE_S = 75.0  # a heartbeat this recent counts as listening (between long-poll windows)
RESULT_TIMEOUT_S = 60.0
HTTP_TIMEOUT_S = 10.0
MAX_TARGET_BYTES = 2048
SUPPRESSED = (
    "suppressed"  # wake_log type of rows that record a skipped wake (not counted by the cap)
)
MAX_SEQS = 100  # message numbers a waiting wake remembers
BUSY_RECHECK_S = 15.0  # how often a wake held for a working session looks whether it is idle now
PANE_RETRY_S = (30.0, 60.0, 120.0, 300.0)  # a tmux wake hub-node did not type: tried again
SKIP_LOG_S = 600.0  # one "why no wake" row per agent and reason in this long, not one per message
SKIPPED = (  # (error code, what the log says); a DM to an agent with a wake leaves one of these or a wake attempt
    ("listening", "not sent: it has a live connection that receives the message"),
    ("recently_seen", "held: seen in the last 75 s; wakes then if still unread"),
    ("quiet_rule", "held: rule 'No wakes' (quiet) applies; wakes when it lifts"),
    ("quiet_hours", "held: its quiet hours; wakes when they end"),
    ("quota", "held: waiting on the usage limit"),
    ("notify_off", "not sent: notifications are off for this room"),
    ("bad_wake", "not sent: its wake setting cannot be read"),
    ("busy", "held: it is working or at a prompt; wakes when idle if still unread"),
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
    if wtype in NODE_TYPES | HTTP_TYPES | GITHUB_TYPES | WEBHOOK_TYPES | EMAIL_TYPES:
        if not isinstance(target, dict) or len(json.dumps(target)) > MAX_TARGET_BYTES:
            raise ValueError(f"wake.target is required for {wtype}")
        out["target"] = _validate_target(wtype, target)
    elif target is not None:
        if not isinstance(target, dict) or len(json.dumps(target)) > MAX_TARGET_BYTES:
            raise ValueError("wake.target must be a small object")
        out["target"] = target
    return out


def _pr_number(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value < 10**7


def _validate_github_target(t: dict[str, Any]) -> dict[str, Any]:
    if not {"repo", "pr"} <= set(t) <= {"repo", "pr", "name", "first_ring_label", "label_mode"}:
        raise ValueError(
            "wake.target for github_comment needs repo and pr (optional name, first_ring_label, label_mode)"
        )
    if not isinstance(t["repo"], str) or not _REPO.fullmatch(t["repo"]):
        raise ValueError("target.repo must look like owner/name")
    if not _pr_number(t["pr"]):
        raise ValueError("target.pr must be a pull request number")
    if "first_ring_label" in t:
        first = t["first_ring_label"]
        if not (
            isinstance(first, dict)
            and set(first) == {"pr", "label"}
            and _pr_number(first["pr"])
            and isinstance(first["label"], str)
            and _GH_LABEL.fullmatch(first["label"])
        ):
            raise ValueError("target.first_ring_label is {pr: number, label: short plain name}")
    if "label_mode" in t:
        if t["label_mode"] not in ("off", "on"):
            raise ValueError('target.label_mode is "off" or "on"')
        if t["label_mode"] == "on" and "first_ring_label" not in t:
            raise ValueError('target.label_mode "on" needs target.first_ring_label')
    if "name" in t and (not isinstance(t["name"], str) or not _NAME.fullmatch(t["name"])):
        raise ValueError("target.name must be a short plain label")
    return dict(t)


def _validate_codex_target(t: dict[str, Any]) -> dict[str, Any]:
    """{port, thread_id?, session_id?}: never a host (the node only connects to 127.0.0.1). session_id = the tmux doorbell to
    use when no app-server answers."""
    if not CODEX_ON:
        raise ValueError("codex wakes are off on this hub (HUB_CODEX_APPSERVER)")
    if not {"port"} <= set(t) <= {"port", "thread_id", "session_id"}:
        raise ValueError("wake.target for codex needs port (optional thread_id, session_id)")
    port = t["port"]
    if isinstance(port, bool) or not isinstance(port, int) or not 1024 <= port <= 65535:
        raise ValueError("target.port must be 1024-65535")
    if "thread_id" in t and (
        not isinstance(t["thread_id"], str) or not _THREAD.fullmatch(t["thread_id"])
    ):
        raise ValueError("target.thread_id must be a Codex thread id")
    if "session_id" in t and (
        not isinstance(t["session_id"], str) or not _SESSION.fullmatch(t["session_id"])
    ):
        raise ValueError("target.session_id must be a UUID")
    return dict(t)


def _validate_target(wtype: str, t: dict[str, Any]) -> dict[str, Any]:
    if wtype == "github_comment":
        return _validate_github_target(t)
    if wtype == "email":
        return dict(email_ring.validate_target(t))
    if wtype == "codex":
        return _validate_codex_target(t)
    keys = {
        "webhook": {"url", "token_item"},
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
    email: email_ring.EmailPolicy = email_ring.EmailPolicy()

    @classmethod
    def from_lists(
        cls,
        hosts: list[str] | None,
        items: list[str] | None,
        email: email_ring.EmailPolicy | None = None,
    ) -> WakePolicy:
        return cls(
            frozenset(h.strip().lower() for h in hosts or [] if h.strip()),
            frozenset(i.strip() for i in items or [] if i.strip()),
            email or email_ring.EmailPolicy(),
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
        if (
            wtype in WEBHOOK_TYPES
        ):  # an external-tier agent's doorbell (MUSE-HUB); admin only, allowlisted host and secret
            if not admin:
                raise PermissionError("webhook wakes can only be configured by an admin")
            self.check_http_target(wtype, wake["target"])
            return
        if (
            wtype in EMAIL_TYPES
        ):  # a persona's or an external agent's doorbell (EMAIL-RING); admin only, allowlisted recipient
            if not admin:
                raise PermissionError("email wakes can only be configured by an admin")
            self.email.check(wake["target"])
            return
        if (
            wtype in GITHUB_TYPES
        ):  # the one doorbell a public-tier agent (a cloud connector) may have; admin only
            if not admin:
                raise PermissionError("github_comment wakes can only be configured by an admin")
            return
        if tier in ("public", "external"):
            raise PermissionError("public and external identities cannot have a wake type")
        if wtype in HTTP_TYPES | UNSUPPORTED_TYPES | WEBHOOK_TYPES:
            if not admin:
                raise PermissionError(f"{wtype} wakes can only be configured by an admin")
            if wtype in HTTP_TYPES | WEBHOOK_TYPES:
                self.check_http_target(wtype, wake["target"])
        elif (
            wtype == "codex" and not admin
        ):  # it names a port on that machine: not an agent's to choose
            raise PermissionError("codex wakes can only be configured by an admin")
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


def gh_cli_token(run: Callable[..., Any] = subprocess.run) -> str | None:
    """`gh auth token` (the Mini's gh login), or None. Blocking (called through a thread); never logged."""
    import shutil

    exe = shutil.which("gh") or next(
        (p for p in ("/opt/homebrew/bin/gh", "/usr/local/bin/gh") if os.path.exists(p)), None
    )
    if exe is None:
        return None
    try:
        res = run(
            [exe, "auth", "token"], capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT_S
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


async def _refused(
    wtype: str,
    target: dict[str, Any],
    policy: WakePolicy,
    resolve: Callable[[str], Awaitable[list[str]]],
) -> str | None:
    """Why nothing may be sent there now, or None. Asked at send time: the allowlists may have changed since the wake was
    configured, and DNS may now point somewhere private."""
    try:
        url = _https_url(target["url"])
        policy.check_http_target(wtype, target)
        addrs = await resolve(urlparse(url).hostname or "")
    except ValueError:
        return "bad_target"
    except OSError:
        return "dns_error"
    return None if addrs and all(_public(a) for a in addrs) else "blocked_address"


# --------------------------------------------------------------------------------------------
# the owner's push channel
# --------------------------------------------------------------------------------------------
class _NoTopic(logging.Filter):
    """httpx logs the address of every request, and whoever knows the topic can read it and write to it."""

    def __init__(self) -> None:
        super().__init__()
        self.urls: set[str] = set()

    def filter(self, record: logging.LogRecord) -> bool:
        text = record.getMessage()
        return not any(url in text for url in self.urls)


_no_topic = _NoTopic()
logging.getLogger("httpx").addFilter(_no_topic)


class NtfyPush:
    """A `Push` (hub/items/push.py) to the owner's own ntfy wake, read at every call; no such wake = not `ready`. `target` (the shape
    of an ntfy wake's) replaces it. What may be pushed is decided before it comes here (system_posts.dispatch_owner and attention).

    Follows docs.ntfy.sh (read 2026-12-28):
      publish/#scheduled-delivery   `At:` takes a Unix time; 10 seconds to 3 days ahead; a scheduled message stays in the server's
                                    cache for 12 h after its delivery
      same, updating / canceling    publishing to /<topic>/<sequence_id> again before delivery replaces the scheduled message; DELETE
                                    /<topic>/<sequence_id> removes it, "so it will never be delivered"; moving a message ahead again
                                    and again is their dead man's switch
      subscribe/api/                `poll=1` returns the cache and closes, `sched=1` adds what is not delivered yet, `sequence_id`
                                    is a field of a message; a replay over 10 MB is cut and says `X-Messages-Truncated: 1`"""

    def __init__(
        self,
        db: Database,
        policy: WakePolicy,
        *,
        target: dict[str, Any] | None = None,
        http: httpx.AsyncClient | None = None,
        secret_reader: Callable[[str], str | None] = keychain_secret,
        resolver: Callable[[str], Awaitable[list[str]]] = resolve_host,
    ) -> None:
        self.db, self.policy, self._fixed = db, policy, target
        self._http, self._secret, self._resolve = http, secret_reader, resolver

    async def _target(self) -> dict[str, Any] | None:
        if self._fixed is not None:
            return self._fixed
        row = await self.db.fetchone(
            "SELECT wake FROM agents WHERE id=? AND revoked_at IS NULL", (OWNER_ID,)
        )
        try:
            wake = json.loads(row["wake"]) if row and row["wake"] else {}
        except ValueError:
            return None
        return wake.get("target") if wake.get("type") == "ntfy" else None

    async def ready(self) -> bool:
        return await self._target() is not None

    async def send(self, push_id: str, text: str, at: datetime | None, critical: bool) -> None:
        headers = {"Title": "Agent Hub", "Priority": "high" if critical else "default"}
        if at is not None:
            headers["At"] = str(int(at.timestamp()))
        await self._call("POST", f"/{push_id}", headers, text.encode())

    async def cancel(self, push_id: str) -> None:
        await self._call("DELETE", f"/{push_id}", {})

    async def find(self, push_id: str) -> bool:
        r = await self._call("GET", "/json?poll=1&sched=1", {})
        for line in r.text.splitlines():
            try:
                m = json.loads(line)
            except ValueError:
                raise PushError("bad_answer") from None
            if m.get("event") == "message" and m.get("sequence_id") == push_id:
                return True
        if r.headers.get("X-Messages-Truncated") == "1":
            raise PushError("replay_cut")  # it may be in the part that was left out
        return False

    async def _call(
        self, method: str, path: str, headers: dict[str, str], body: bytes | None = None
    ) -> httpx.Response:
        target = await self._target()
        if target is None:
            raise PushError("no_channel")
        code = await _refused("ntfy", target, self.policy, self._resolve)
        if code:
            raise Unreachable(code) if code == "dns_error" else PushError(code)
        if "token_item" in target:
            token = await asyncio.to_thread(self._secret, target["token_item"])
            if not token:
                raise PushError("no_token")
            headers["Authorization"] = f"Bearer {token}"
        url = str(httpx.URL(target["url"])).rstrip("/")  # as httpx writes it, also in its log
        _no_topic.urls.add(url)
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            r = await client.request(method, url + path, content=body, headers=headers)
        except httpx.HTTPError:
            raise Unreachable("http_error") from None
        finally:
            if self._http is None:
                await client.aclose()
        if r.status_code >= 300:
            raise PushError(f"http_{r.status_code}")
        return r


# --------------------------------------------------------------------------------------------
# the dispatcher
# --------------------------------------------------------------------------------------------
@dataclass
class _Pending:
    count: int = 0
    rooms: Counter[str] = field(default_factory=Counter)
    due: float = 0.0  # epoch seconds
    capped_logged_until: float = 0.0
    senders: Counter[str] = field(
        default_factory=Counter
    )  # hub-verified sender ids (metadata, never content)
    marks: dict[str, int] = field(
        default_factory=dict
    )  # room id -> newest triggering seq (lapse detection)
    kept: bool = False  # it carried a wake from wake_held: while it waits, it goes back there
    seqs: list[int] = field(default_factory=list)  # the newest messages it is about (TASK-244)
    # TASK-244: it carries a release ring. Its items already count as pushed, so it waits in wake_held and goes whatever is read
    release: bool = False
    room: bool = (
        False  # ROOM-RING-BUNDLE: it carries a room message, so sending it opens a bundle window
    )


@dataclass
class _Ring:
    at: float
    marks: dict[str, int]
    rerung: float | None = None  # when the one reminder comment was posted
    last: float | None = (
        None  # when the newest ring or retry of this episode went out (the floor clock)
    )
    anchor: float | None = (
        None  # when the newest ring that was not a retry went out (the schedule clock)
    )
    retries: int = 0  # retries sent since the anchor; a newer ring restarts the count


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
        gh_token: Callable[[], str | None] = gh_cli_token,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_per_hour: int = MAX_PER_HOUR,
        policy: WakePolicy | None = None,
        resolver: Callable[[str], Awaitable[list[str]]] = resolve_host,
        mailer: email_ring.Mailer = email_ring.send_smtp,
        retry_schedule: tuple[float, ...] = ring_retry.DEFAULT_SCHEDULE_S,
    ) -> None:
        self.retry_schedule = retry_schedule
        self.policy = policy or WakePolicy()
        self._mailer = mailer
        self._resolve = resolver
        self.db, self.notifier, self.default_tz = db, notifier, default_tz
        self._http, self._secret, self._clock = http, secret_reader, clock
        self._gh_token = gh_token
        self.max_per_hour = max_per_hour
        self._pending: dict[str, _Pending] = {}
        self._skip_logged: dict[tuple[str, str], float] = {}
        self._last_fired: dict[str, float] = {}
        self._awaiting: dict[str, _Await] = {}
        self._pane_retry: dict[str, tuple[int, float]] = {}  # agent -> (refusals, next look)
        self._last_seq = 0
        self._ops_pings: deque[float] = deque()
        self._ops_logged_until = 0.0
        self._rings: dict[str, _Ring] = {}  # github rings not yet followed by a read
        self._lapsed: dict[str, _Ring] = {}  # alerted; cleared when the agent reads
        self._lapse_loaded = False  # rings/lapses are persisted in hub_state (key wake_rings)
        self._failed_logged: dict[
            tuple[str, str], float
        ] = {}  # (agent, error) -> next #ops post allowed

    def _now(self) -> float:
        return self._clock().timestamp()

    # ---- feed ------------------------------------------------------------------------------
    async def on_message(self, seq: int) -> None:
        """Decide wakes for one committed message."""
        row = await self.db.fetchone(
            "SELECT m.sender_id, m.mentions, m.cc, m.kind, m.data, m.thread_root, r.kind AS rkind, r.name AS rname, r.id AS rid"
            " FROM messages m JOIN rooms r ON r.id = m.room_id WHERE m.seq = ?",
            (seq,),
        )
        if row is None:
            return
        try:
            mentions = set(json.loads(row["mentions"]) if row["mentions"] else [])
        except ValueError:
            mentions = set()
        cc = set(
            json.loads(row["cc"] or "[]")
        )  # ROOM-ADDRESSING: for their information, never rung
        addressing = await addressed.addressing_mode(self.db)
        would_skip: list[tuple[str, str]] = []  # (agent, wake|push): rings `on` would not have made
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
        held = await quota.held(self.db, seq)  # TASK-237: no wake for what waits
        dm = row["rkind"] == "dm"
        if (
            row["kind"]
            in (
                "task_update",
                "task",
            )
        ):  # notices.rings_sql: routine and progress updates, and self-posted team cards, ring nobody
            may = await notices.audience(self.db, seq)
            members = [m for m in members if m["agent_id"] in may]
        for m in members:
            if m["revoked_at"] or (m["expires_at"] and m["expires_at"] <= now_iso):
                continue
            if m["agent_id"] in cc:
                continue
            why = dm and bool(m["wake"])  # a DM to an agent with a wake is never dropped silently
            if m["agent_id"] in held:
                if why:
                    await self._skip(m["agent_id"], "quota")
                continue
            if m["notify"] == "none":
                if why:
                    await self._skip(m["agent_id"], "notify_off")
                continue
            direct_to = (
                dm
                or m["agent_id"] in mentions
                or (  # THREAD-RING: only a reply can be for someone through its thread
                    row["thread_root"] is not None
                    and await addressed.thread_reply_for(self.db, seq, m["agent_id"])
                )
            )
            # ROOM-ADDRESSING: hearing the whole room rings only while the mode is not `on` (Ayman keeps it)
            by_room = not direct_to and m["notify"] == "all"
            if by_room and m["agent_id"] != OWNER_ID:
                if addressing == "shadow" and (path := self._ring_path(m)):
                    would_skip.append((m["agent_id"], path))
                if addressing == "on":
                    continue
            if not (direct_to or by_room):
                continue
            # rule quiet_hours_no_wakes, asked before anything else: also an agent that is listening now may not be later
            if await rules.hold_wake(self.db, m["agent_id"]):
                if why:
                    await self._skip(m["agent_id"], "quiet_rule")
                continue
            if not m["wake"]:
                continue
            try:
                wake = json.loads(m["wake"])
            except ValueError:
                await self._skip(m["agent_id"], "bad_wake")
                continue
            if wake.get("type") in NOOP_TYPES or wake.get("type") not in WAKE_TYPES:
                continue
            if self.notifier.is_listening(m["agent_id"]) or m["connected"]:
                if dm:
                    await self._skip(m["agent_id"], "listening")
                continue  # push is enough: it is listening
            if attention.ON and m["agent_id"] == OWNER_ID and not await self._owner_may(seq, row):
                continue  # TASK-244: it waits in its room and the digest
            direct = m["agent_id"] != OWNER_ID and (dm or m["agent_id"] in mentions)
            bundle = await ring_retry.bundle_s(self.db, m["agent_id"])
            if bundle and await ring_retry.rings_at_once(self.db, seq, m["agent_id"]):
                bundle = 0.0
            until = None  # ROOM-RING-BUNDLE: the end of the open window this message falls in
            if bundle and (w := await ring_retry.window(self.db, m["agent_id"])):
                until = w[1] if self._now() < w[1] else None
            if (m["heartbeat_at"] or "") > grace and not (
                direct and wake["type"] in NEVER_LIVE_TYPES
            ):
                # alive is not listening (a session that just started, or one with no channel): not dropped, looked at again
                wait = max(LIVE_GRACE_S, until - self._now() if until else 0)
                await self._later(
                    m["agent_id"], label, row["sender_id"], row["rid"], seq, wait, bool(bundle)
                )
                continue
            if until and m["agent_id"] not in self._pending:  # a wake already waiting takes it
                await self._collect(
                    m["agent_id"], label, wake, row["sender_id"], row["rid"], seq, until
                )
                continue
            await self._note(
                m["agent_id"],
                label,
                wake,
                m["machine"],
                row["sender_id"],
                row["rid"],
                seq,
                room=bool(bundle),
            )
        if would_skip:
            async with self.db.write() as c:
                for agent_id, path in would_skip:
                    await audit(
                        c, row["sender_id"], "room.would_skip", agent_id,
                        {"seq": seq, "room": row["rid"], "via": path},
                    )  # fmt: skip
        await self._owner_watch(seq, row, label)

    def _ring_path(self, m: Any) -> str | None:
        """How this member would be rung at all: "push" (it is listening), "wake" (it has one), or None."""
        if self.notifier.is_listening(m["agent_id"]) or m["connected"]:
            return "push"
        try:
            kind = json.loads(m["wake"]).get("type") if m["wake"] else None
        except (ValueError, AttributeError):
            return None
        return "wake" if kind in WAKE_TYPES and kind not in NOOP_TYPES else None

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
                data = json.loads(row["data"]) if row["data"] else {}
            except ValueError:
                data = {}
            # not one that waits for a card or a date, nor one whose question has reached him by itself
            if data.get("state") == "input_required" and not data.get("not_him"):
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
            "SELECT 1 FROM members mem JOIN messages m ON m.seq = ? WHERE mem.room_id = ? AND mem.agent_id = ?"
            f" AND (mem.notify = 'all' OR ? = 'dm' OR {addressed.thread_sql('mem.agent_id')})"
            f" AND {notices.rings_sql('mem.agent_id')}",  # noqa: S608 (fixed text)
            (seq, row["rid"], OWNER_ID, row["rkind"]),
        )
        if already is not None:
            return
        if (
            reason != INPUT_LABEL
            and row["kind"] != "system"
            and not await self._ops_budget(OWNER_ID)
        ):
            return  # a flooded #ops cannot spend the budget real DMs and input_required need
        if attention.ON and not await self._owner_may(seq, row):
            return  # TASK-244
        await self._note(OWNER_ID, reason, wake, a["machine"], row["sender_id"], row["rid"], seq)

    async def _owner_may(self, seq: int, row: Any) -> bool:
        """TASK-244. The class of a message the hub did not class itself comes from where it was posted, never from what it
        says: nothing an agent sends interrupts him by itself."""
        cls, ring, subject, source = attention.REPORT, False, f"msg:{seq}", None
        if row["kind"] == "task_update":  # a hub-written kind: the task's own state machine
            try:
                data = json.loads(row["data"]) if row["data"] else {}
            except ValueError:
                data = {}
            if data.get("state") == "input_required":
                # an agent waits on him now: it rings, once an hour per task and within that agent's share of the day
                cls, ring, source = attention.QUESTION, True, row["sender_id"]
                subject = f"input:{source}:{data.get('task') or seq}"
        return await attention.allow(
            self.db, seq, cls, subject, self._clock(), ring=ring, source=source
        )

    async def _release_held(self) -> None:
        """Quiet hours are over: one ring for everything that waited."""
        now = self._clock()
        covers = await attention.queued_due(self.db, now)
        if not await attention.release(self.db, now):
            return
        a = await self.db.fetchone(
            "SELECT wake, machine, revoked_at FROM agents WHERE id=?", (OWNER_ID,)
        )
        if a is None or a["revoked_at"] or not a["wake"]:
            return
        wake = json.loads(a["wake"])
        if wake.get("type") in WAKE_TYPES and wake.get("type") not in NOOP_TYPES:
            await self._note(OWNER_ID, attention.RELEASE_LABEL, wake, a["machine"], covers=covers)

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
        self,
        agent_id: str,
        label: str,
        wake: dict[str, Any],
        machine: str | None,
        sender: str | None = None,
        room_id: str | None = None,
        seq: int | None = None,
        covers: Sequence[int] = (),  # TASK-244: the queued messages a release ring is for
        room: bool = False,
    ) -> None:
        st = self._pending.setdefault(agent_id, _Pending())
        first = st.count == 0
        st.room = st.room or room
        self._count(st, label, sender, room_id, seq)
        st.seqs = [*st.seqs, *covers][-MAX_SEQS:]
        if (
            covers
        ):  # kept: while it waits (own quiet hours, min interval) a restart must not lose it
            st.release = st.kept = True
        if held := await self._take(agent_id):  # this wake covers what was held back
            self._merge(st, held)
        if first:
            interval = self._interval(wake)
            last = self._last_fired.get(agent_id)
            now = self._now()
            st.due = now if last is None or now - last >= interval else last + interval
        await self._fire_due(agent_id)

    @staticmethod
    def _interval(wake: dict[str, Any]) -> int:
        """The floor between two wakes of this agent: its own `min_interval_s`, never below its type's."""
        interval = int(wake.get("min_interval_s", DEFAULT_INTERVAL_S))
        if wake.get("type") in GITHUB_TYPES:
            return max(interval, GITHUB_MIN_INTERVAL_S)
        if wake.get("type") in WEBHOOK_TYPES:
            return max(interval, WEBHOOK_MIN_INTERVAL_S)
        if wake.get("type") in EMAIL_TYPES:
            return max(interval, email_ring.MIN_INTERVAL_S)
        return interval

    async def _collect(
        self,
        agent_id: str,
        label: str,
        wake: dict[str, Any],
        sender: str,
        room_id: str,
        seq: int,
        until: float,
    ) -> None:
        """ROOM-RING-BUNDLE: a room message inside the window of the last room ring joins ONE trailing wake at its end. It waits
        in wake_held, so a restart keeps it; a wake that goes meanwhile (a DM) takes it along, and reading ends it."""
        st = _Pending(room=True)
        self._count(st, label, sender, room_id, seq)
        due = until
        if (last := self._last_fired.get(agent_id)) is not None:
            due = max(due, last + self._interval(wake))
        await self._hold(agent_id, st, due)

    async def _open_window(self, agent_id: str, wid: str) -> None:
        """A wake with a room message is going out as wake_log row `wid`: collect what follows, if it does go out
        (ring_retry.window looks). An open window is not extended."""
        span = await ring_retry.bundle_s(self.db, agent_id)
        current = await ring_retry.window(self.db, agent_id)
        now = self._now()
        if not span or (current and now < current[1]):
            return
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES (?,?,?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (f"{ring_retry.WINDOW_KEY}:{agent_id}", f"{now},{now + span},{wid}", utc_now()),
            )

    async def _skip(self, agent_id: str, code: str) -> None:
        """Say in wake_log why a message brought no wake (once per agent and reason per SKIP_LOG_S)."""
        now = self._now()
        if self._skip_logged.get((agent_id, code), 0.0) > now:
            return
        self._skip_logged[(agent_id, code)] = now + SKIP_LOG_S
        await self._log(agent_id, SUPPRESSED, dict(SKIPPED)[code], ok=False, error=code)

    async def _later(
        self,
        agent_id: str,
        label: str,
        sender: str,
        room_id: str,
        seq: int,
        wait: float = LIVE_GRACE_S,
        room: bool = False,
    ) -> None:
        st = _Pending(room=room)
        self._count(st, label, sender, room_id, seq)
        await self._hold(agent_id, st, self._now() + wait)
        await self._skip(agent_id, "recently_seen")

    async def _hold(self, agent_id: str, st: _Pending, due: float) -> None:
        """Keep a wake for later in the database (table wake_held), so a hub restart does not lose it."""
        async with self.db.write() as c:
            row = await (
                await c.execute("SELECT due, data FROM wake_held WHERE agent_id=?", (agent_id,))
            ).fetchone()
            if row is not None:
                self._merge(st, self._unpack(row["data"]))
                due = min(due, row["due"])
            data = {"count": st.count, "rooms": st.rooms, "senders": st.senders, "marks": st.marks}
            data["capped"], data["seqs"] = st.capped_logged_until, st.seqs
            data["release"], data["room"] = st.release, st.room
            await c.execute(
                "INSERT OR REPLACE INTO wake_held(agent_id, due, data) VALUES (?,?,?)",
                (agent_id, due, json.dumps(data)),
            )

    async def _take(self, agent_id: str) -> _Pending | None:
        if await self.db.fetchone("SELECT 1 FROM wake_held WHERE agent_id=?", (agent_id,)) is None:
            return None
        async with self.db.write() as c:
            row = await (
                await c.execute("SELECT data FROM wake_held WHERE agent_id=?", (agent_id,))
            ).fetchone()
            await c.execute("DELETE FROM wake_held WHERE agent_id=?", (agent_id,))
        return None if row is None else self._unpack(row["data"])

    @staticmethod
    def _unpack(data: str) -> _Pending:
        d = json.loads(data)
        return _Pending(
            count=d["count"],
            rooms=Counter(d["rooms"]),
            senders=Counter(d["senders"]),
            marks=d["marks"],
            capped_logged_until=d.get("capped", 0.0),
            kept=True,
            seqs=d.get("seqs", []),
            release=d.get("release", False),
            room=d.get("room", False),
        )

    async def _busy(self, agent_id: str) -> bool:
        """Its hooks say it is working, or waiting at a permission prompt (TASK-232). No word from the hooks: not busy."""
        row = await self.db.fetchone(
            "SELECT state, at FROM agent_beacons WHERE agent_id=?", (agent_id,)
        )
        if row is None or row["state"] not in ("working", "blocked_permission"):
            return False
        age = self._now() - datetime.fromisoformat(row["at"].replace("Z", "+00:00")).timestamp()
        return age < (
            hook_presence.STALE_S if row["state"] == "working" else hook_presence.BLOCKED_MAX_S
        )

    @staticmethod
    def _merge(into: _Pending, other: _Pending) -> None:
        into.count += other.count
        into.rooms.update(other.rooms)
        into.senders.update(other.senders)
        into.kept = into.kept or other.kept
        into.release = into.release or other.release
        into.room = into.room or other.room
        into.seqs = sorted({*into.seqs, *other.seqs})[-MAX_SEQS:]
        into.capped_logged_until = max(into.capped_logged_until, other.capped_logged_until)
        for room_id, seq in other.marks.items():
            into.marks[room_id] = max(into.marks.get(room_id, 0), seq)

    async def _look_again(self, agent_id: str) -> None:
        """The wake held back for a recently seen agent: sent now if a message it was for is still unread."""
        st = await self._take(agent_id)
        if st is None:
            return
        unread = not st.marks
        for room_id, seq in st.marks.items():
            m = await self.db.fetchone(
                "SELECT last_read_seq FROM members WHERE room_id=? AND agent_id=?",
                (room_id, agent_id),
            )
            unread = unread or (
                m is not None
                and m["last_read_seq"] < seq
                and not await reminders.nothing_waits(
                    self.db, agent_id, room_id, m["last_read_seq"], seq
                )
            )
        if not (unread or st.release):
            return
        a = await self.db.fetchone(
            "SELECT a.wake, a.revoked_at, a.expires_at, p.connected FROM agents a LEFT JOIN presence p ON p.agent_id=a.id WHERE a.id=?",
            (agent_id,),
        )
        if (
            a is None
            or a["revoked_at"]
            or not a["wake"]
            or (a["expires_at"] and a["expires_at"] <= utc_now())
        ):
            return
        if not st.release and (self.notifier.is_listening(agent_id) or a["connected"]):
            await self._skip(agent_id, "listening")
            return
        pending = self._pending.setdefault(agent_id, _Pending())
        if pending.count == 0:
            pending.due = self._now()
        self._merge(pending, st)
        await self._fire_due(agent_id)

    @staticmethod
    def _count(
        st: _Pending, label: str, sender: str | None, room_id: str | None, seq: int | None
    ) -> None:
        st.count += 1
        st.rooms[label] += 1
        if sender:
            st.senders[sender] += 1
        if seq:
            st.seqs = [*st.seqs, seq][-MAX_SEQS:]
        if room_id and seq:
            st.marks[room_id] = max(st.marks.get(room_id, 0), seq)

    async def wake_unread(self, agent_id: str) -> bool:
        """One wake for everything unread that is for the agent (rule quiet_hours_no_wakes just lifted): the same filters,
        quiet hours, caps and delivery as a new message. False when there is nothing to wake it for, or no way to."""
        grace = (self._clock() - timedelta(seconds=LIVE_GRACE_S)).strftime("%Y-%m-%dT%H:%M:%S.%f")[
            :-3
        ] + "Z"
        a = await self.db.fetchone(
            "SELECT a.wake, a.revoked_at, a.expires_at, p.connected, p.heartbeat_at FROM agents a"
            " LEFT JOIN presence p ON p.agent_id=a.id WHERE a.id=?",
            (agent_id,),
        )
        if (
            a is None
            or a["revoked_at"]
            or (a["expires_at"] and a["expires_at"] <= utc_now())
            or not a["wake"]
        ):
            return False
        try:
            wake = json.loads(a["wake"])
        except ValueError:
            return False
        if wake.get("type") in NOOP_TYPES or wake.get("type") not in WAKE_TYPES:
            return False
        if self.notifier.is_listening(agent_id) or a["connected"]:
            return False  # it is listening: its own channel or doorbell sees the quiet end
        rows = await self.db.fetchall(
            "SELECT m.seq, m.sender_id, r.id AS rid, r.name AS rname, r.kind AS rkind,"
            f" {addressed.mention_sql(':me')} AS mentioned FROM members mem"
            " JOIN rooms r ON r.id=mem.room_id JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
            " WHERE mem.agent_id=:me AND m.sender_id != :me AND mem.notify != 'none'"
            f" AND (m.expires_at IS NULL OR m.expires_at > :now) AND ({addressed.hears_all_sql(':me')} OR {addressed.addressed_sql(':me')})"
            f" AND {quota.NOT_HELD_SQL} AND {notices.rings_sql(':me')} ORDER BY m.seq DESC LIMIT 100",
            {"me": agent_id, "now": utc_now()},
        )
        if not rows:
            return False
        direct = agent_id != OWNER_ID and any(r["rkind"] == "dm" or r["mentioned"] for r in rows)
        if (a["heartbeat_at"] or "") > grace and not (
            direct and wake["type"] in NEVER_LIVE_TYPES
        ):  # alive is not listening: look again
            for r in rows:
                await self._later(
                    agent_id, room_label(r["rname"], r["rkind"]), r["sender_id"], r["rid"], r["seq"]
                )
            return True
        st = self._pending.setdefault(agent_id, _Pending())
        if st.count == 0:
            st.due = self._now()
            for r in rows:
                self._count(
                    st, room_label(r["rname"], r["rkind"]), r["sender_id"], r["rid"], r["seq"]
                )
        await self._fire_due(agent_id)
        return True

    # ---- timing ----------------------------------------------------------------------------
    async def tick(self) -> None:
        """Fire coalesced wakes that are due; expire node requests that never got an answer."""
        now = self._now()
        for agent_id, (tries, due) in list(self._pane_retry.items()):
            if due <= now:
                self._pane_retry[agent_id] = (tries, float("inf"))  # one try per refusal
                try:
                    if not await self.wake_unread(agent_id):
                        self._pane_retry.pop(agent_id, None)  # read, or nothing to ring
                except ReadStalled:
                    self._pane_retry[agent_id] = (tries, due)  # not tried: the retried tick does
                    raise
        for agent_id in [a for a, st in self._pending.items() if st.count and st.due <= now]:
            await self._fire_due(agent_id)
        for row in await self.db.fetchall("SELECT agent_id FROM wake_held WHERE due <= ?", (now,)):
            await self._look_again(row["agent_id"])
        try:
            await self._check_lapses()
        except Exception:
            log.exception("doorbell lapse check failed")
        if attention.ON:
            try:
                await self._release_held()
            except Exception:
                log.exception("releasing held attention items failed")
        for wid in [w for w, a in self._awaiting.items() if a.deadline <= now]:
            a = self._awaiting.pop(wid)
            await self._finish(wid, ok=False, error="no_result")
            log.warning("wake got no result", extra={"agent_id": a.agent_id, "wake_id": wid})

    async def _fire_due(self, agent_id: str) -> None:
        st = self._pending.get(agent_id)
        if st is None or st.count == 0:
            return
        if st.due > self._now():
            await self._keep_waiting(agent_id, st)
            return
        a = await self.db.fetchone(
            "SELECT wake, machine, revoked_at FROM agents WHERE id = ?", (agent_id,)
        )
        if a is None or a["revoked_at"] or not a["wake"]:
            self._pending.pop(agent_id, None)
            return
        wake = json.loads(a["wake"])
        if await self._in_quiet_hours(agent_id, wake, st):
            return
        if await rules.hold_wake(self.db, agent_id):
            self._pending.pop(
                agent_id, None
            )  # nothing is kept: the quiet end looks at what is unread (wake_unread)
            await self._skip(agent_id, "quiet_rule")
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
            await self._keep_waiting(agent_id, st)
            return
        busy = wake.get("type") == "tmux" and await self._busy(agent_id)
        # looked at again right before it goes: they may have started since the first look
        if await self._in_quiet_hours(agent_id, wake, st):
            return
        if agent_id == OWNER_ID and attention.ON and await self._owner_quiet(st):
            return
        if st.count == len(st.seqs) and await reminders.all_out_of_date(self.db, st.seqs):
            self._pending.pop(agent_id, None)  # the cards it asked about need nothing any more
            return
        count, rooms = st.count, st.rooms
        self._pending.pop(agent_id, None)
        if busy:
            # typing into a working pane would merge into what it is doing: kept, and sent once it is idle
            await self._hold(agent_id, st, self._now() + BUSY_RECHECK_S)
            await self._skip(agent_id, "busy")
            return
        self._last_fired[agent_id] = self._now()
        await self._send(agent_id, wake, a["machine"], count, rooms, st)

    async def _in_quiet_hours(self, agent_id: str, wake: dict[str, Any], st: _Pending) -> bool:
        """Its own quiet hours are on: the wake waits (one coalesced wake when they end)."""
        quiet, ends = quiet_state(wake.get("quiet_hours"), self._clock(), self.default_tz)
        if not quiet or ends is None:
            return False
        st.due = ends.timestamp()
        await self._skip(agent_id, "quiet_hours")
        await self._keep_waiting(agent_id, st)
        return True

    async def _owner_quiet(self, st: _Pending) -> bool:
        """TASK-244 at send time: what was allowed before Ayman's quiet hours does not ring inside them."""
        now = self._clock()
        if not await attention.put_off(self.db, st.seqs, now):
            return False
        until = attention.quiet_until(now)
        if self._pending.get(OWNER_ID) is st:
            if st.seqs or until is None:
                del self._pending[OWNER_ID]  # queued: the end of the quiet hours rings once for it
            else:  # no message to queue (a wake kept by an older hub): it waits here
                st.due = until.timestamp()
                await self._keep_waiting(OWNER_ID, st)
        return True

    async def _keep_waiting(self, agent_id: str, st: _Pending) -> None:
        """A wake that carries a kept one goes back to the database while it waits, so a hub restart cannot lose it."""
        if st.kept and self._pending.get(agent_id) is st:
            del self._pending[agent_id]
            await self._hold(agent_id, st, st.due)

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
        st: _Pending | None = None,
    ) -> None:
        wtype = wake["type"]
        text = summary_text(count, rooms)
        wid = new_id()
        if st is not None and st.room:
            await self._open_window(agent_id, wid)
        if wtype in GITHUB_TYPES:
            await self._github_wake(agent_id, wake["target"], count, rooms, st, wid)
            return
        if wtype in WEBHOOK_TYPES:
            await self._webhook_wake(agent_id, wake["target"], st, wid)
            return
        if wtype in EMAIL_TYPES:
            await self._email_wake(agent_id, wake["target"], st, wid)
            return
        if wtype in UNSUPPORTED_TYPES:
            await self._log(agent_id, wtype, text, ok=False, error="unsupported_type", wid=wid)
            return
        if wtype == "codex" and not CODEX_ON:  # configured while it was on
            await self._log(agent_id, wtype, text, ok=False, error="codex_off", wid=wid)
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

    # ---- github_comment (TASK-124) -----------------------------------------------------------
    @staticmethod
    def github_text(
        name: str, count: int, rooms: Counter[str], senders: Counter[str] | None
    ) -> str:
        """The ENTIRE comment. Counts, hub-verified sender ids and room labels only; never message content (ADR 0008)."""
        noun = "message" if count == 1 else "messages"
        ids = [i for i, _ in (senders or Counter()).most_common() if _AGENT.fullmatch(i)]
        who = (
            ", ".join(ids[:5]) + (f" +{len(ids) - 5} more" if len(ids) > 5 else "")
            if ids
            else "an agent"
        )
        labels = sorted({r or "a direct message" for r in rooms})
        where = ", ".join(labels[:4]) + (f" +{len(labels) - 4} more" if len(labels) > 4 else "")
        return f"hub: {count} new {noun} for {name} - from {who} in {where}. Read your hub inbox."

    async def _github_token(self) -> str | None:
        """`gh auth token` first (Ayman's gh login on the Mini), then the Keychain item agent-hub-github."""
        return await asyncio.to_thread(self._gh_token) or await asyncio.to_thread(
            self._secret, GITHUB_TOKEN_ITEM
        )

    @staticmethod
    def _github_headers(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "agent-hub-doorbell",
        }

    async def _ring_label(self, target: dict[str, Any]) -> tuple[bool, str | None]:
        """DUET-LABEL-RING: remove the label (404 = it was not there), then add it: the add is the event that wakes."""
        try:
            repo = str(target["repo"])
            first = target["first_ring_label"]
            pr, label = int(first["pr"]), str(first["label"])
            if not (_REPO.fullmatch(repo) and pr > 0 and _GH_LABEL.fullmatch(label)):
                raise ValueError
        except (KeyError, ValueError, TypeError):
            return False, "bad_target"
        token = await self._github_token()
        if not token:
            return False, "no_token"
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        url = f"https://api.github.com/repos/{repo}/issues/{pr}/labels"
        headers = self._github_headers(token)
        try:
            r = await client.delete(f"{url}/{quote(label, safe='')}", headers=headers)
            if r.status_code >= 300 and r.status_code != 404:
                return False, f"http_{r.status_code}"
            r = await client.post(url, json={"labels": [label]}, headers=headers)
            return (True, None) if r.status_code < 300 else (False, f"http_{r.status_code}")
        except httpx.HTTPError:
            return False, "http_error"
        finally:
            if self._http is None:
                await client.aclose()

    async def _post_comment(self, target: dict[str, Any], text: str) -> tuple[bool, str | None]:
        """One content-free PR comment (gh token, then Keychain). Returns (ok, error)."""
        ok, error = False, None
        try:
            repo, pr = str(target["repo"]), int(target["pr"])
            if not _REPO.fullmatch(repo) or pr <= 0:
                raise ValueError
        except (KeyError, ValueError, TypeError):
            ok, error = False, "bad_target"
        else:
            token = await self._github_token()
            if not token:
                ok, error = False, "no_token"
            else:
                client = self._http or httpx.AsyncClient(
                    timeout=HTTP_TIMEOUT_S, follow_redirects=False
                )
                try:
                    r = await client.post(
                        f"https://api.github.com/repos/{repo}/issues/{pr}/comments",
                        json={"body": text},
                        headers=self._github_headers(token),
                    )
                    ok = r.status_code < 300
                    error = None if ok else f"http_{r.status_code}"
                except httpx.HTTPError:
                    ok, error = False, "http_error"
                finally:
                    if self._http is None:
                        await client.aclose()
        return ok, error

    async def _github_wake(
        self,
        agent_id: str,
        target: dict[str, Any],
        count: int,
        rooms: Counter[str],
        st: _Pending | None,
        wid: str,
    ) -> None:
        name = str(target.get("name") or agent_id)
        if target.get("label_mode") == "on":
            ok, error = await self._ring_label(target)
            if ok:
                await self._log(agent_id, "github_comment", "label", ok=True, error=None, wid=wid)
                await self._note_ring(agent_id, st)
                return
            # the comment below is this ring; the failed try is logged and does not count toward the cap
            log.warning("label ring failed", extra={"agent_id": agent_id, "error": error})
            await self._log(agent_id, SUPPRESSED, "label ring failed", ok=False, error=error)
        text = self.github_text(name, count, rooms, st.senders if st else None)
        ok, error = await self._post_comment(target, text)
        await self._log(agent_id, "github_comment", text, ok=ok, error=error, wid=wid)
        if ok:
            await self._note_ring(agent_id, st)
        else:
            await self._owner_alert(
                f"Doorbell for {owner_label(agent_id, name)} failed ({error}): the GitHub PR comment on "
                f"{target.get('repo')}#{target.get('pr')} was not posted. "
                + (
                    "Store a GitHub token in the Keychain item agent-hub-github."
                    if error == "no_token"
                    else "Check the token, the repo and the PR number."
                ),
                "doorbell_failed",
                (agent_id, str(error)),
            )

    async def _webhook_wake(
        self,
        agent_id: str,
        target: dict[str, Any],
        st: _Pending | None,
        wid: str,
        retry: int = 0,
    ) -> None:
        """One content-free POST (MUSE-HUB). Same ring/lapse bookkeeping as github_comment; a failure is logged and told to the owner."""
        text = WEBHOOK_BODY["message"]
        ok, error = await self._http_wake("webhook", target, text)
        await self._log(
            agent_id, "webhook", f"{RETRY} {retry}" if retry else text, ok=ok, error=error, wid=wid
        )
        if ok:
            await self._note_ring(agent_id, st, retry=retry)
        else:
            await self._owner_alert(
                f"Doorbell for {owner_label(agent_id, agent_id)} failed ({error}): the webhook POST to "
                f"{urlparse(str(target.get('url'))).hostname} was not accepted. "
                + (
                    "Store the secret in the Keychain item named in its wake target."
                    if error == "no_token"
                    else "Check the URL, the secret and the host allowlist."
                ),
                "doorbell_failed",
                (agent_id, str(error)),
            )

    async def _email_wake(
        self,
        agent_id: str,
        target: dict[str, Any],
        st: _Pending | None,
        wid: str,
        retry: int = 0,
    ) -> None:
        """One content-free mail (EMAIL-RING). Same ring/lapse bookkeeping as github_comment, but no reminder mail: a second mail
        would start a second run, so a lapse goes straight to the alert."""
        error: str | None = None
        at = self._clock()
        number = await self._email_day_count(agent_id) + 1
        text = email_ring.subject(str(target.get("name", agent_id)), at, number)
        try:
            to = self.policy.email.check(
                target
            )  # configured AND again when sent: the env may have changed
            name = str(target["name"])
        except (ValueError, KeyError):
            to, name, error = "", "", email_ring.E_CONFIG
        if error is None and await Limits.is_paused(self.db):
            error = "paused"  # the global pause: nothing is sent while it lasts
        if error is None and await self._email_count(agent_id) >= self.policy.email.daily_cap:
            error = "daily_cap"
        password = None
        if error is None:
            password = await asyncio.to_thread(self._secret, email_ring.KEYCHAIN_ITEM)
            if not password:
                error = email_ring.E_NO_PASSWORD
        fingerprint = email_ring.fingerprint(password) if password else ""
        if error is None and await self._auth_blocked(fingerprint):
            error = (
                email_ring.E_AUTH_BLOCKED
            )  # a refused login is not retried per message: Gmail would lock the account
        if error is None:
            try:
                await asyncio.to_thread(
                    self._mailer, self.policy.email.sender, to, name, str(password), at, number
                )
            except (
                Exception
            ) as e:  # reduced to a class at once: an SMTP error text can carry the login
                error = email_ring.classify(e)
                if error == email_ring.E_AUTH:
                    await self._block_auth(fingerprint)
        password = None
        await self._log(
            agent_id,
            "email",
            f"{RETRY} {retry}" if retry else text,
            ok=error is None,
            error=error,
            wid=wid,
        )
        await self._email_audit(agent_id, error)
        if error is None:
            await self._note_ring(agent_id, st, retry=retry)
        elif error not in (
            "paused",
            email_ring.E_AUTH_BLOCKED,
        ):  # a pause is the owner's choice; a blocked login was alerted once
            await self._owner_alert(
                f"Doorbell for {owner_label(agent_id, agent_id)} failed ({error}): the ring mail was not sent. "
                + {
                    email_ring.E_NO_PASSWORD: f"Store the Gmail app password in the Keychain item {email_ring.KEYCHAIN_ITEM}.",
                    email_ring.E_CONFIG: "Check HUB_EMAIL_RING_FROM, HUB_EMAIL_RING_TO and the wake's recipient.",
                    "daily_cap": "It hit its daily ring cap (HUB_EMAIL_RING_DAILY_CAP).",
                    email_ring.E_AUTH: "Gmail refused the login: no more mail is sent until the app password in the Keychain changes "
                    "(or `hub agent email-ring-clear`).",
                }.get(error, "Check the sender account, its app password and the network."),
                "doorbell_failed",
                (agent_id, error),
            )

    async def _auth_blocked(self, fingerprint: str) -> bool:
        """After a refused login nothing is sent until the Keychain password differs from the one that failed (or an admin clears it)."""
        row = await self.db.fetchone(
            "SELECT value FROM hub_state WHERE key=?", (email_ring.AUTH_BLOCK_KEY,)
        )
        return row is not None and row["value"] == fingerprint

    async def _block_auth(self, fingerprint: str) -> None:
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?, 'email_ring')"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (email_ring.AUTH_BLOCK_KEY, fingerprint, utc_now()),
            )

    async def _email_day_count(self, agent_id: str) -> int:
        """Mails sent today (UTC) to this agent: the ring counter in the subject."""
        day = self._clock().strftime("%Y-%m-%dT00:00:00.000Z")
        row = await self.db.fetchone(
            "SELECT COUNT(*) n FROM wake_log WHERE agent_id=? AND type='email' AND ok=1 AND at >= ?",
            (agent_id, day),
        )
        return int(row["n"]) if row else 0

    async def _email_count(self, agent_id: str) -> int:
        since = (self._clock() - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        row = await self.db.fetchone(
            "SELECT COUNT(*) n FROM wake_log WHERE agent_id=? AND type='email' AND ok=1 AND at > ?",
            (agent_id, since),
        )
        return int(row["n"]) if row else 0

    async def _email_audit(self, agent_id: str, error: str | None) -> None:
        try:
            async with self.db.write() as c:
                await audit(
                    c,
                    "system",
                    "wake.email.sent" if error is None else "wake.email.failed",
                    agent_id,
                    {} if error is None else {"error": error},  # a class, never a message
                )
        except Exception:  # never fail the wake loop over an audit row
            log.exception("email wake audit failed")

    async def _owner_alert(
        self, text: str, alert: str, key: tuple[str, str], *, once_per_hour: bool = True
    ) -> None:
        """One line to Ayman (it names agents and repos; the console's Needs-you lists it); the same (agent, reason) at most hourly."""
        now = self._now()
        if once_per_hour:
            if self._failed_logged.get(key, 0) > now:
                return
            self._failed_logged[key] = now + 3600
        ts = self._clock().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        try:
            await system_posts.notify_owner(
                self.db,
                self.notifier,
                text,
                {"alert": alert, "agent": key[0]},
                at=ts,
                cls=attention.REPORT,
            )
        except Exception:  # never fail the wake loop over an alert
            log.exception("owner alert failed")

    async def _has_read(self, agent_id: str, ring: _Ring) -> bool:
        """A read since the ring: a cursor at or past the triggering message in every room it rang for, or a heartbeat after the ring.
        A room where only reminders are left whose card needs nothing any more counts as read: there is nothing to ring for again."""
        at = datetime.fromtimestamp(ring.at, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        hb = await self.db.fetchone(
            "SELECT heartbeat_at FROM presence WHERE agent_id=?", (agent_id,)
        )
        if hb and (hb["heartbeat_at"] or "") > at:
            return True
        if not ring.marks:
            return False
        for room_id, seq in ring.marks.items():
            m = await self.db.fetchone(
                "SELECT last_read_seq FROM members WHERE room_id=? AND agent_id=?",
                (room_id, agent_id),
            )
            if m is None or (
                m["last_read_seq"] < seq
                and not await reminders.nothing_waits(
                    self.db, agent_id, room_id, m["last_read_seq"], seq
                )
            ):
                return False
        return True

    async def _note_ring(self, agent_id: str, st: _Pending | None, retry: int = 0) -> None:
        """A ring went out: start (or extend) the episode the lapse alert and the retry watch. A retry never clears its own mark."""
        await (
            self._load_lapses()
        )  # a lapsed agent is tracked too: its newer rings are retried (no second alert)
        now = self._now()
        marks = dict(st.marks) if st else {}
        prev = self._rings.get(agent_id)
        if prev is None:
            self._rings[agent_id] = _Ring(now, marks, last=now, anchor=now)
        else:
            prev.marks.update(marks)
            prev.last = now
            if not retry:  # a newer ring restarts the schedule
                prev.anchor, prev.retries = now, 0
        await self._save_lapses()

    async def _load_lapses(self) -> None:
        """Restore rings and lapses a restart would otherwise forget (once per process)."""
        if self._lapse_loaded:
            return
        self._lapse_loaded = True
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key='wake_rings'")
        try:
            data = json.loads(row["value"]) if row else {}
            for name, into in (("rings", self._rings), ("lapsed", self._lapsed)):
                for agent_id, r in (data.get(name) or {}).items():
                    marks = {str(k): int(v) for k, v in (r.get("marks") or {}).items()}
                    into.setdefault(
                        agent_id,
                        _Ring(
                            float(r["at"]),
                            marks,
                            float(r["rerung"]) if r.get("rerung") is not None else None,
                            float(r["last"]) if r.get("last") is not None else None,
                            float(r["anchor"]) if r.get("anchor") is not None else None,
                            int(r.get("retries") or 0),
                        ),
                    )
        except (ValueError, TypeError, KeyError, AttributeError):
            pass  # a damaged row is worth nothing: start clean

    async def _save_lapses(self) -> None:
        value = json.dumps(
            {
                name: {
                    a: {
                        "at": r.at,
                        "marks": r.marks,
                        "rerung": r.rerung,
                        "last": r.last,
                        "anchor": r.anchor,
                        "retries": r.retries,
                    }
                    for a, r in d.items()
                }
                for name, d in (("rings", self._rings), ("lapsed", self._lapsed))
            }
        )
        async with self.db.write() as c:
            await c.execute(
                "INSERT INTO hub_state(key, value, updated_at) VALUES ('wake_rings', ?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (value, utc_now()),
            )

    async def _check_lapses(self) -> None:
        await self._load_lapses()

        def snap() -> Any:
            return (
                {a: (r.rerung, r.retries) for a, r in self._rings.items()},
                set(self._lapsed),
            )

        before = snap()
        try:
            await self._check_lapses_inner()
        finally:
            if snap() != before:
                await self._save_lapses()

    async def _rering(self, agent_id: str, ring: _Ring) -> None:
        """20 min without a read: ONE reminder comment before the #ops alert. If it cannot be
        posted the failure is already logged/alerted by the normal path; the ring still moves on
        to the lapse alert after another 20 min."""
        ring.rerung = self._now()
        row = await self.db.fetchone("SELECT wake FROM agents WHERE id=?", (agent_id,))
        try:
            wake = json.loads(row["wake"]) if row and row["wake"] else {}
        except ValueError:
            wake = {}
        target, wtype = wake.get("target", {}), wake.get("type")
        unread = await self._unread(agent_id, ring)
        name = str(target.get("name") or agent_id)
        text = (
            f"hub: reminder - {max(unread, 1)} unread message(s) for {name}. Read your hub inbox."
        )
        if wtype in WEBHOOK_TYPES:
            ok, error = await self._http_wake("webhook", target, WEBHOOK_BODY["message"])
            await self._log(
                agent_id, "webhook", WEBHOOK_BODY["message"], ok=ok, error=error, wid=new_id()
            )
            return
        ok, error = await self._post_comment(target, text)
        await self._log(agent_id, "github_comment", text, ok=ok, error=error, wid=new_id())

    async def _unread(self, agent_id: str, ring: _Ring) -> int:
        unread = 0
        for room_id in ring.marks:
            r = await self.db.fetchone(
                "SELECT COUNT(*) n FROM messages m WHERE m.room_id=? AND m.seq >"
                " COALESCE((SELECT last_read_seq FROM members WHERE room_id=? AND agent_id=?), 0)",
                (room_id, room_id, agent_id),
            )
            unread += int(r["n"]) if r else 0
        return unread

    async def _retry(self, agent_id: str, ring: _Ring) -> bool:
        """RING-RETRY: the receiving side sometimes drops a ring without an error. At each offset of the retry schedule after
        the newest ring, still unread, send one more through the same mechanism (a new subject/text), at most len(schedule). Only called by _check_lapses_inner, which has
        asked whether the agent is quiet (hold_wake). Respects the global pause, the agent's quiet hours, its min interval,
        the hourly cap and (email) the daily cap. True = it went out."""
        a = await self.db.fetchone("SELECT wake, revoked_at FROM agents WHERE id=?", (agent_id,))
        try:
            wake = json.loads(a["wake"]) if a and a["wake"] and not a["revoked_at"] else {}
        except ValueError:
            wake = {}
        wtype, target = wake.get("type"), wake.get("target") or {}
        now = self._now()
        if wtype not in GITHUB_TYPES | WEBHOOK_TYPES | EMAIL_TYPES:
            ring.retries = len(
                self.retry_schedule
            )  # no retry for this kind of wake: do not look again
            return False
        if await Limits.is_paused(self.db):
            return False  # looked at again after the resume
        quiet, _ends = quiet_state(wake.get("quiet_hours"), self._clock(), self.default_tz)
        floor = float(wake.get("min_interval_s") or 0)
        if wtype in EMAIL_TYPES:
            floor = max(floor, email_ring.MIN_INTERVAL_S)
        if quiet or now - (ring.last or ring.at) < floor:
            return False
        if len(await self._recent_wakes(agent_id)) >= self.max_per_hour:
            return False
        ring.retries += 1
        n = ring.retries
        wid = new_id()
        if wtype in EMAIL_TYPES:
            await self._email_wake(agent_id, target, None, wid, retry=n)
        elif wtype in WEBHOOK_TYPES:
            await self._webhook_wake(agent_id, target, None, wid, retry=n)
        else:
            unread = await self._unread(agent_id, ring)
            name = str(target.get("name") or agent_id)
            stamp = self._clock().strftime("%H:%M:%S")
            text = f"hub: retry - {max(unread, 1)} unread message(s) for {name} (ring {stamp} UTC). Read your hub inbox."
            ok, error = await self._post_comment(target, text)
            await self._log(agent_id, "github_comment", f"{RETRY} {n}", ok=ok, error=error, wid=wid)
            if ok:
                await self._note_ring(agent_id, None, retry=n)
        return True

    async def _wake_type(self, agent_id: str) -> str | None:
        row = await self.db.fetchone("SELECT wake FROM agents WHERE id=?", (agent_id,))
        try:
            return (json.loads(row["wake"]) if row and row["wake"] else {}).get("type")
        except ValueError:
            return None

    async def _check_lapses_inner(self) -> None:
        now = self._now()
        lapse_after = ring_retry.lapse_after_s(
            self.retry_schedule, LAPSE_AFTER_S
        )  # after the last retry had its chance
        for agent_id, ring in list(self._lapsed.items()):
            if await self._has_read(agent_id, ring):
                del self._lapsed[agent_id]  # it read: the doorbell works again
        for agent_id, ring in list(self._rings.items()):
            if await self._has_read(agent_id, ring):
                del self._rings[agent_id]
            elif await rules.hold_wake(self.db, agent_id):
                continue  # quiet: no reminder (it would wake it) and no alarm that it has not read; both wait
            elif (
                ring.retries < len(self.retry_schedule)
                and ring.rerung is None
                and now - (ring.anchor or ring.at) >= self.retry_schedule[ring.retries]
                and now - ring.at < lapse_after
                and await self._retry(agent_id, ring)
            ):
                pass  # one more ring went out; the lapse alert keeps its own clock
            elif agent_id in self._lapsed:
                if now - ring.at >= lapse_after:  # one alert per lapse: no second alert or reminder
                    del self._rings[agent_id]
            elif (
                ring.rerung is None
                and now - ring.at >= lapse_after
                and await self._wake_type(agent_id) not in EMAIL_TYPES
            ):
                await self._rering(agent_id, ring)
            elif (ring.rerung is not None and now - ring.rerung >= LAPSE_AFTER_S) or (
                ring.rerung is None and now - ring.at >= lapse_after
            ):  # (the second case is an email ring: no reminder mail, straight to the alert)
                del self._rings[agent_id]
                self._lapsed[agent_id] = ring
                if (await unread.outages(self.db)).get(agent_id, {}).get("alerted"):
                    continue  # UNREAD-ALARM already told Ayman of this silence
                row = await self.db.fetchone(
                    "SELECT wake, inbox_to FROM agents WHERE id=?", (agent_id,)
                )
                if row and row["inbox_to"]:
                    continue  # SEND-ONLY-FORWARD: another agent reads for it, and is watched itself
                try:
                    cfg = json.loads(row["wake"]) if row and row["wake"] else {}
                    name = str(cfg.get("target", {}).get("name") or agent_id)
                except ValueError:
                    cfg, name = {}, agent_id
                fix = (
                    f"Check that {owner_label(agent_id, name)} is running and its webhook reaches it."
                    if cfg.get("type") in WEBHOOK_TYPES
                    else f"Check that the ring mail reached {owner_label(agent_id, name)} and that its run started."
                    if cfg.get("type") in EMAIL_TYPES
                    else f"Open {owner_label(agent_id, name)} once so it re-subscribes."
                )
                await self._owner_alert(
                    f"{owner_label(agent_id, name)}'s doorbell may have lapsed: no read in 20 minutes after a ring. {fix}",
                    "doorbell_lapsed",
                    (agent_id, "lapsed"),
                    once_per_hour=False,  # the lapsed/read state machine already allows one alert per lapse
                )

    async def _http_wake(
        self, wtype: str, target: dict[str, Any], text: str
    ) -> tuple[bool, str | None]:
        if code := await _refused(wtype, target, self.policy, self._resolve):
            return False, code
        url = target["url"]  # redirects are never followed
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            if wtype == "webhook":
                token = await asyncio.to_thread(self._secret, target["token_item"])
                if not token:
                    return False, "no_token"
                # the body is the fixed doorbell text; no idempotency key, a failed POST is logged, never retried
                r = await client.post(
                    url, json=WEBHOOK_BODY, headers={"Authorization": f"Bearer {token}"}
                )
            elif wtype == "ntfy":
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
        if ok and self._pane_retry:  # it was typed: the next refusal starts its own count
            row = await self.db.fetchone("SELECT agent_id FROM wake_log WHERE id=?", (wid,))
            if row is not None:
                self._pane_retry.pop(row["agent_id"], None)
        if error == CODEX_AUTH_REJECTED:
            await self._codex_refused(wid)
        elif error and error.startswith("pane_") and error != "pane_not_found":
            await self._pane_not_ready(wid)

    async def _pane_not_ready(self, wid: str) -> None:
        """TEAM-WAKE-FROM-START: hub-node did not type (a dialog, a half-written line, a turn in progress): looked at again, not lost."""
        row = await self.db.fetchone("SELECT agent_id FROM wake_log WHERE id=?", (wid,))
        if row is None:
            return
        tries, _ = self._pane_retry.get(row["agent_id"], (0, 0.0))
        # never given up while something is unread: the last wait repeats (a dialog may be answered hours later)
        wait = PANE_RETRY_S[min(tries, len(PANE_RETRY_S) - 1)]
        self._pane_retry[row["agent_id"]] = (tries + 1, self._now() + wait)

    async def _codex_refused(self, wid: str) -> None:
        """W2-3: a Codex app-server turned the node's token away: only Ayman can fix that. Fixed words and the agent id,
        once an hour per agent."""
        row = await self.db.fetchone("SELECT agent_id, at FROM wake_log WHERE id=?", (wid,))
        if row is None:
            return
        agent = row["agent_id"]
        earlier = await self.db.fetchone(
            "SELECT 1 FROM wake_log WHERE agent_id=? AND error=? AND id != ? AND julianday(at) > julianday(?) - 1.0/24",
            (agent, CODEX_AUTH_REJECTED, wid, row["at"]),
        )
        if earlier is not None:
            return
        try:
            await system_posts.notify_owner(
                self.db,
                self.notifier,
                f"Codex wake for {agent} failed: its app-server refused the hub node's token. Check "
                "HUB_NODE_CODEX_TOKEN_FILE and the server's --ws-token-file on that machine.",
                {"alert": "codex_auth", "agent": agent},
                cls=attention.INTERRUPT,  # a broken bridge
                subject=f"codex-auth:{agent}",
                source=attention.HUB,
            )
        except Exception:  # never fail the wake loop over an alert
            log.exception("codex refusal alert failed")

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
    async def _tick_retrying(self) -> None:
        """One tick; one that a stalled read cut short runs again at once, not a second later."""
        for again in (True, False):
            try:
                await self.tick()
            except ReadStalled:
                log.exception("wake tick failed%s", ", retrying at once" if again else "")
                if again:
                    continue
            except Exception:
                log.exception("wake tick failed")
            return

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
                await self._tick_retrying()
        finally:
            self.notifier.untap(tap)
