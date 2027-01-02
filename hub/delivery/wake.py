"""Wake dispatcher (docs/20 §6, §8; ADR 0008): the doorbell for agents that are not listening.

After a message commits, every recipient WITHOUT a live connection whose configured wake type can
be rung gets one: for DMs, @mentions and rooms with notify=all. A wake carries NO message content,
only "N new messages in <room>"; the agent then reads through MCP. Wakes are coalesced within the
agent's min_interval_s (default 60 s), capped at 30 per agent per hour, silenced in quiet hours,
and every attempt leaves a wake_log row.

RECEIVED (hub/delivery/received.py) decides whether a ring is still wanted. Whatever waits, for whatever reason, waits in the table
wake_held and nowhere else. A send that fails for a passing reason goes back there (SEND_RETRY_S); a refusal is told to Ayman. Once a
minute `_ring_unrung` rings for mail that never led to a ring at all. What a wake type is, is said once, in KINDS.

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
                   #ops with the reason. Lapse detection: if the agent has neither received the messages nor made any call for 20 minutes
                   after a ring, ONE line says its doorbell may have lapsed; it resets when the agent does either. ADMIN-configured only,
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
from email.utils import parsedate_to_datetime
from typing import Any, NamedTuple
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from hub import alive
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
    received,
    reminders,
    ring_retry,
    signed_out,
    unread,
)
from hub.delivery.notify import Notifier
from hub.items.push import PushError, Unreachable
from hub.limits.manager import Limits
from hub.messages import attention, say_once, system_posts
from hub.rooms.errors import HubError
from hub.rules import guard as rule_locks
from hub.rules import service as rules
from hub.teams import cloud, cloud_members

log = logging.getLogger("hub.wake")


@dataclass(frozen=True)
class WakeKind:
    """What a wake type IS. Every rule that differs by type reads it here; a type that is not in KINDS cannot be configured, and one
    cannot be added without answering both questions."""

    via: str  # client = nothing to do here | node | http | webhook | github | email | none yet (accepted, never sent)
    # Typing into it can disturb a person or a turn, and it may be about to read by itself: someone "seen just now" is looked at again
    # after LIVE_GRACE_S. False: it reads only when it is rung, so what is addressed to it rings at once, seen just now or not.
    interactive: bool
    # A second ring for the same mail is only a second nudge. False: it would start a second session, so a send that may have
    # arrived is never repeated.
    again: bool


KINDS: dict[str, WakeKind] = {
    "connected": WakeKind("client", interactive=True, again=False),
    "channel": WakeKind("client", interactive=True, again=False),
    "stop_hook": WakeKind("client", interactive=True, again=False),
    "resume": WakeKind("node", interactive=True, again=False),
    "tmux": WakeKind("node", interactive=True, again=True),
    "codex": WakeKind("node", interactive=True, again=False),
    "routine": WakeKind("http", interactive=False, again=False),
    "cloud_session": WakeKind(
        "node", interactive=False, again=False
    ),  # a follow-up into a running cloud session (NIGHT-8)
    "ntfy": WakeKind("http", interactive=False, again=True),
    "email": WakeKind("email", interactive=False, again=True),
    "sms": WakeKind("none yet", interactive=False, again=False),
    "slack": WakeKind("none yet", interactive=False, again=False),
    "github_comment": WakeKind("github", interactive=False, again=True),
    "webhook": WakeKind("webhook", interactive=False, again=True),
    "none": WakeKind("client", interactive=True, again=False),
}


def _via(*how: str) -> frozenset[str]:
    return frozenset(name for name, kind in KINDS.items() if kind.via in how)


WAKE_TYPES = tuple(KINDS)
NOOP_TYPES = _via("client")
NODE_TYPES = _via("node")
# W2-3: wake a Codex session through its app-server on the machine's loopback. Off unless set; admin-configured only
CODEX_ON = os.environ.get("HUB_CODEX_APPSERVER", "") in ("1", "true", "on")
_THREAD = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CODEX_AUTH_REJECTED = "codex_auth_rejected"  # hub_node/codex.py says it
HTTP_TYPES = _via("http")
CLOUD_WAKES = frozenset(
    {"routine", "cloud_session"}
)  # what starts a cloud session, or goes into one
UNSUPPORTED_TYPES = _via("none yet")
EMAIL_TYPES = _via("email")
GITHUB_TYPES = _via("github")
WEBHOOK_TYPES = _via("webhook")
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
# Waits before a wake that did not go out is tried again. The last one repeats: never given up while its mail is unread.
PANE_RETRY_S = (30.0, 60.0, 120.0, 300.0)  # hub-node did not type (a dialog, a half-written line)
SEND_RETRY_S = (
    60.0,
    300.0,
    900.0,
    1800.0,
)  # a passing error: the network, a 5xx, "slow down", a sleeping laptop
MAX_RETRY_AFTER_S = 3600.0  # a server may ask for more time than our own wait, up to this
NODE_OFFLINE = "node_offline"  # nothing left the hub: may always be tried again
UNRUNG_AFTER_S = 60.0  # mail for an agent that is this old and never led to a ring is looked at again (_ring_unrung)
UNRUNG_LOOKBACK_S = 24 * 3600  # older mail is history: no storm after a long stop
# E6: after a stop of STOPPED_S everything owed rings at once. For SPREAD_S: SPREAD_AT_ONCE of them, the rest SPREAD_EVERY_S apart;
# who has unread words of Ayman's never waits. How long it was away: the time the hub's own check writes every minute (hub/alive.py).
STOPPED_S, SPREAD_S, SPREAD_AT_ONCE, SPREAD_EVERY_S = 600, 600, 3, 20
SKIP_LOG_S = 600.0  # one "why no wake" row per agent and reason in this long, not one per message
SKIPPED = (  # (error code, what the log says); a DM to an agent with a wake leaves one of these or a wake attempt
    (
        "listening",
        "not sent: it is listening for this message; rung if it stops and has not got it",
    ),
    ("recently_seen", "held: seen in the last 75 s; wakes then if still unread"),
    ("quiet_rule", "held: rule 'No wakes' (quiet) applies; wakes when it lifts"),
    ("quiet_hours", "held: its quiet hours; wakes when they end"),
    ("quota", "held: waiting on the usage limit"),
    ("notify_off", "not sent: notifications are off for this room"),
    ("bad_wake", "not sent: its wake setting cannot be read"),
    ("busy", "held: it is working or at a prompt; wakes when idle if still unread"),
    ("signed_out", "held: its Claude session is signed out; wakes when it works again"),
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
        "cloud_session": {"session_id"},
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
    if wtype == "cloud_session":
        if not isinstance(t["session_id"], str) or not cloud.SESSION_ID.fullmatch(t["session_id"]):
            raise ValueError("target.session_id is a cloud session id (session_... or cse_...)")
    elif wtype in NODE_TYPES:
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
        self,
        wake: dict[str, Any],
        *,
        tier: str,
        admin: bool,
        self_set: bool = False,
        cloud_member: bool = False,
    ) -> None:
        """Raise PermissionError (403) or ValueError (422) if this setter may not install `wake`.

        - public / external identities: only `none` (bridges are admin-configured, phase 4). They come in from outside, so nothing
          of theirs may make the hub call an address, type on a machine or start a session that uses the plan. One exception:
          `cloud_member`, a public agent that Ayman put in a team, for which Ayman sets the start of its own saved task
          (CLOUD-MEMBERS; the caller establishes both, and it is asked again at every ring: cloud_members.may_ring)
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
        member = cloud_member and tier == "public" and wtype in CLOUD_WAKES
        if tier in ("public", "external") and not member:
            raise PermissionError("public and external identities cannot have a wake type")
        if wtype in HTTP_TYPES | UNSUPPORTED_TYPES | WEBHOOK_TYPES:
            if not admin:
                raise PermissionError(f"{wtype} wakes can only be configured by an admin")
            if wtype in HTTP_TYPES | WEBHOOK_TYPES:
                self.check_http_target(wtype, wake["target"])
        elif wtype == "cloud_session" and not admin:  # it spends plan usage
            raise PermissionError("cloud_session wakes can only be configured by an admin")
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
    seqs: list[int] = field(default_factory=list)  # the newest messages it is about (TASK-244)
    fails: int = 0  # sends in a row that did not go out for a passing reason
    not_before: float = (
        0.0  # a server asked for this much patience: a newer message does not cut it short
    )
    # TASK-244: it carries a release ring. Its items already count as pushed, so it waits in wake_held and goes whatever is read
    release: bool = False
    room: bool = (
        False  # ROOM-RING-BUNDLE: it carries a room message, so sending it opens a bundle window
    )
    spread: float = 0.0  # E6: the end of the line after a long stop that it has its place in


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
    seqs: list[int] = field(default_factory=list)  # the newest messages it rang for

    def about(self) -> list[int]:
        return self.seqs or list(
            self.marks.values()
        )  # a ring kept by an older hub has only the marks


class _Slot(NamedTuple):
    """A ring's place under the caps (`_reserve`)."""

    wid: str  # its row in wake_log
    number: int = 0  # a mail: the how manieth today (UTC), the counter in its subject
    day_full: bool = False  # a mail: the daily cap was reached before it


@dataclass
class _Await:
    agent_id: str
    node_id: str
    deadline: float
    st: _Pending
    wtype: str


class Sent(NamedTuple):
    """How a send ended. `wait` set = it did not arrive for a reason that passes: try again, in no less than this many seconds."""

    ok: bool
    error: str | None = None
    wait: float | None = None
    body: Any = None  # a routine fire's answer: it names the session it started


def _retry_after(r: httpx.Response, now: datetime) -> float | None:
    """What the server asked for: `Retry-After` in seconds or as a date, or GitHub's rate limit reset (it says 403 for that too)."""
    text = r.headers.get("retry-after", "").strip()
    wait: float | None = None
    if text.isdigit():
        wait = float(text)
    elif text:
        with contextlib.suppress(ValueError, TypeError):
            wait = (parsedate_to_datetime(text) - now).total_seconds()
    elif r.headers.get("x-ratelimit-remaining") == "0":
        with contextlib.suppress(ValueError):
            wait = float(r.headers.get("x-ratelimit-reset", "")) - now.timestamp()
    return None if wait is None else min(max(wait, 0.0), MAX_RETRY_AFTER_S)


def answer(r: httpx.Response, now: datetime) -> Sent:
    """Accepted, refused (a wrong token, address or right: only a person can fix it), or a passing error."""
    if r.status_code < 300:
        return Sent(True)
    asked = _retry_after(r, now)
    passing = (
        r.status_code >= 500
        or r.status_code in (408, 425, 429)
        or (r.status_code == 403 and asked is not None)
    )
    return Sent(False, f"http_{r.status_code}", (asked or 0.0) if passing else None)


NO_ANSWER = Sent(False, "http_error", 0.0)  # the network, or the other side hung up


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
        repair_targets: bool = False,
    ) -> None:
        self.retry_schedule = retry_schedule
        self.repair_targets = repair_targets  # E4: off = only written down what would be taken away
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
        self._unrung_due = 0.0  # when _ring_unrung looks next
        self._unrung_failed = False
        self._failing: set[str] = set()  # agents whose wake failed since the last one that did not
        self._settled_at = 0.0  # after a start: until then a session that was listening may still be on its way back
        self._spread_until = self._spread_next = 0.0
        self._spread_sent = 0
        self._last_seq = 0
        self._ops_pings: deque[float] = deque()
        self._ops_logged_until = 0.0
        self._rings: dict[str, _Ring] = {}  # github rings not yet followed by a read
        self._lapsed: dict[str, _Ring] = {}  # alerted; cleared when the agent reads
        self._lapse_loaded = False  # rings/lapses are persisted in hub_state (key wake_rings)
        self._loading = asyncio.Lock()
        self._deciding: dict[
            str, asyncio.Lock
        ] = {}  # agent -> held while _fire_due decides about its waiting wake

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
            if self._hears(m["agent_id"], m["connected"], row["rid"], row["rname"], direct_to):
                if dm:
                    await self._skip(m["agent_id"], "listening")
                continue  # push is enough; if it did not arrive after all, _ring_unrung finds it
            if attention.ON and m["agent_id"] == OWNER_ID and not await self._owner_may(seq, row):
                continue  # TASK-244: it waits in its room and the digest
            at_once = direct_to and self._rung_at_once(m["agent_id"], wake)
            bundle = await ring_retry.bundle_s(self.db, m["agent_id"])
            if bundle and await ring_retry.rings_at_once(self.db, seq, m["agent_id"]):
                bundle = 0.0
            until = None  # ROOM-RING-BUNDLE: the end of the open window this message falls in
            if bundle and (w := await ring_retry.window(self.db, m["agent_id"])):
                until = w[1] if self._now() < w[1] else None
            if (m["heartbeat_at"] or "") > grace and not at_once:
                # alive is not listening (a session that just started, or one with no channel): not dropped, looked at again
                wait = max(LIVE_GRACE_S, until - self._now() if until else 0)
                st = _Pending(room=bool(bundle))
                self._count(st, label, row["sender_id"], row["rid"], seq)
                await self._later(m["agent_id"], st, wait)
                continue
            if until:  # a wake that is already waiting takes it along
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

    def _hears(
        self, agent_id: str, connected: Any, room_id: str, room_name: str | None, direct: bool
    ) -> bool:
        """It is listening, and what is open would give it THIS message (a wait on another room would not)."""
        return bool(connected) or self.notifier.hands_over(agent_id, (room_id, room_name), direct)

    @staticmethod
    def _rung_at_once(agent_id: str, wake: dict[str, Any]) -> bool:
        """What is addressed to it does not wait for "seen just now": nobody sits there. Ayman keeps the hold: he is a person
        looking at his console, not a cloud agent."""
        return agent_id != OWNER_ID and not KINDS[wake["type"]].interactive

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
            if data.get("state") == "input_required" and not data.get("not_him"):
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
        if covers:
            st.release = True
        if held := await self._take(agent_id):  # this wake covers what was held back
            self._merge(st, held)
        if first:
            interval = self._interval(wake)
            last = self._last_fired.get(agent_id)
            now = self._now()
            st.due = now if last is None or now - last >= interval else last + interval
        st.due = max(st.due, st.not_before)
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
        if not span:
            return
        async with self.db.write() as c:
            current = await ring_retry.window(self.db, agent_id)
            now = self._now()
            if current and now < current[1]:
                return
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

    async def _later(self, agent_id: str, st: _Pending, wait: float = LIVE_GRACE_S) -> None:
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
                due = max(min(due, row["due"]), st.not_before)
            data = {"count": st.count, "rooms": st.rooms, "senders": st.senders, "marks": st.marks}
            data["capped"], data["seqs"] = st.capped_logged_until, st.seqs
            data["release"], data["room"] = st.release, st.room
            data["fails"], data["not_before"], data["spread"] = st.fails, st.not_before, st.spread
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
            seqs=d.get("seqs", []),
            release=d.get("release", False),
            room=d.get("room", False),
            fails=d.get("fails", 0),
            spread=d.get("spread", 0.0),
            not_before=d.get("not_before", 0.0),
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
        into.fails = max(into.fails, other.fails)
        into.not_before = max(into.not_before, other.not_before)
        into.spread = max(into.spread, other.spread)
        into.release = into.release or other.release
        into.room = into.room or other.room
        into.seqs = sorted({*into.seqs, *other.seqs})[-MAX_SEQS:]
        into.capped_logged_until = max(into.capped_logged_until, other.capped_logged_until)
        for room_id, seq in other.marks.items():
            into.marks[room_id] = max(into.marks.get(room_id, 0), seq)

    async def _look_again(self, agent_id: str) -> None:
        """A wake that waited is due: sent now if a message it was for has still not been received and still asks for something."""
        st = await self._take(agent_id)
        if st is None:
            return
        try:
            wanted = await self._still_wanted(agent_id, st)
        except BaseException as e:
            # it was taken out of the database: back it goes (also when the hub is being stopped), due now for a stalled read,
            # because that tick runs again at once (_tick_retrying)
            wait = 0 if isinstance(e, ReadStalled) else 60
            await self._keep_waiting(agent_id, st, self._now() + wait)
            raise
        if wanted:
            pending = self._pending.setdefault(agent_id, _Pending())
            if pending.count == 0:
                pending.due = self._now()
            self._merge(pending, st)
            await self._fire_due(agent_id)

    async def _still_wanted(self, agent_id: str, st: _Pending) -> bool:
        about = st.seqs or list(st.marks.values())
        open_ = await received.still_open(self.db, agent_id, about, outsider=agent_id == OWNER_ID)
        if about and not open_ and not st.release:
            return False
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
            return False
        if st.release or not all(
            self._hears(agent_id, a["connected"], r["rid"], r["rname"], r["direct"]) for r in open_
        ):
            return True
        await self._skip(agent_id, "listening")
        if st.fails:  # its failed send is on record, so _ring_unrung would take it for rung
            await self._keep_waiting(agent_id, st, self._now() + LIVE_GRACE_S)
        return False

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

    def _count_all(self, st: _Pending, rows: list[Any]) -> None:
        for r in rows:
            self._count(st, room_label(r["rname"], r["rkind"]), r["sender_id"], r["rid"], r["seq"])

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
        rows = await self.db.fetchall(
            "SELECT m.seq, m.sender_id, r.id AS rid, r.name AS rname, r.kind AS rkind,"
            f" {addressed.addressed_sql(':me')} AS direct FROM members mem"
            " JOIN rooms r ON r.id=mem.room_id JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
            f" WHERE mem.agent_id=:me AND m.sender_id != :me AND mem.notify != 'none' AND NOT {received.received_sql()}"
            f" AND (m.expires_at IS NULL OR m.expires_at > :now) AND ({addressed.hears_all_sql(':me')} OR {addressed.addressed_sql(':me')})"
            f" AND {quota.NOT_HELD_SQL} AND {notices.rings_sql(':me')} ORDER BY m.seq DESC LIMIT 100",
            {"me": agent_id, "now": utc_now()},
        )
        rows = [  # what it is listening for, its own channel or wait gives it
            r
            for r in rows
            if not self._hears(agent_id, a["connected"], r["rid"], r["rname"], r["direct"])
        ]
        if not rows:
            return False
        at_once = any(r["direct"] for r in rows) and self._rung_at_once(agent_id, wake)
        if (a["heartbeat_at"] or "") > grace and not at_once:  # alive is not listening: look again
            held = _Pending()
            self._count_all(held, rows)
            await self._later(agent_id, held)  # one write, however many
            return True
        st = self._pending.setdefault(agent_id, _Pending())
        if st.count == 0:
            st.due = self._now()
            self._count_all(st, rows)
        await self._fire_due(agent_id)
        return True

    # ---- timing ----------------------------------------------------------------------------
    async def tick(self) -> bool:
        """Fire coalesced wakes that are due; expire node requests that never got an answer. False = a step that is caught here
        failed: the pass is not a good one."""
        now, well = self._now(), True
        for agent_id in [a for a, st in self._pending.items() if st.count and st.due <= now]:
            well = await self._guarded(agent_id, self._fire_due) and well
        for agent_id in await signed_out.lapse(self.db, now):
            well = await self._guarded(agent_id, self._ring_again) and well
        for row in await self.db.fetchall("SELECT agent_id FROM wake_held WHERE due <= ?", (now,)):
            if self._starting() and await self._somebody_sits_there(row["agent_id"]):
                continue  # its channel is reconnecting too: typed into for nothing at every deploy
            well = await self._guarded(row["agent_id"], self._look_again) and well
        try:
            await self._ring_unrung()
        except Exception:
            log.exception("looking for mail that was never rung failed")
            well = False
        try:
            await cloud.sweep(self.db, self.notifier, self._clock())
        except Exception:
            log.exception("silent cloud sessions not looked at")
            well = False
        try:
            await self._check_lapses()
        except Exception:
            log.exception("doorbell lapse check failed")
            well = False
        if attention.ON:
            try:
                await self._release_held()
            except Exception:
                log.exception("releasing held attention items failed")
                well = False
        for wid in [w for w, a in self._awaiting.items() if a.deadline <= now]:
            a = self._awaiting.pop(wid)
            await self._finish(wid, a, ok=False, error="no_result")
            log.warning("wake got no result", extra={"agent_id": a.agent_id, "wake_id": wid})
        # both are looked at once a minute and fail then, while this runs every second: what is broken stays broken in between
        return well and not self._unrung_failed and len(self._failing) < alive.Rows.BAD_IN_A_ROW

    async def after_a_stop(self) -> None:
        """At a start: was the hub away long? Then what is owed rings in a line, not all at once. Read before this hub's own check
        writes for the first time, a minute after the start."""
        row = await self.db.fetchone("SELECT value FROM hub_state WHERE key=?", (alive.PROBE_KEY,))
        try:
            last = datetime.fromisoformat(row["value"]).timestamp() if row else self._now()
            away = self._now() - last
        except (TypeError, ValueError):
            away = 0.0
        if away > STOPPED_S:
            self._spread_until, self._spread_next, self._spread_sent = (
                self._now() + SPREAD_S,
                0.0,
                0,
            )
            log.warning("away for %d s: rings go in a line", away)

    async def _in_line(self, agent_id: str, st: _Pending) -> bool:
        """E6: True = its turn is later (`st.due` says when); it was given its place in the line."""
        now = self._now()
        if now >= self._spread_until or st.spread == self._spread_until:
            return False
        st.spread = self._spread_until
        self._spread_sent += 1
        if self._spread_sent <= SPREAD_AT_ONCE or await self.db.fetchone(
            "SELECT 1 FROM members mem JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
            " WHERE mem.agent_id=? AND m.sender_id=? LIMIT 1",
            (agent_id, OWNER_ID),
        ):
            return False
        self._spread_next = max(self._spread_next, now) + SPREAD_EVERY_S
        st.due = st.not_before = self._spread_next
        return True

    async def _ring_again(self, agent_id: str) -> None:
        """SIGNED-OUT-HOLD: the word lapsed and the ring it cost is gone: ring for what is still unread."""
        if not await Limits.is_paused(self.db) and not await rules.hold_wake(self.db, agent_id):
            await self.wake_unread(agent_id)

    def _starting(self) -> bool:
        return (
            0 < self._settled_at - self._now() < 2 * LIVE_GRACE_S
        )  # (a clock that jumps back ends it)

    async def _somebody_sits_there(self, agent_id: str) -> bool:
        kind = KINDS.get(await self._wake_type(agent_id) or "")
        return kind is not None and kind.interactive

    async def _guarded(self, agent_id: str, step: Callable[[str], Awaitable[None]]) -> bool:
        """One agent's wake that cannot be handled now neither stops the others nor is lost: it is tried again in a minute. False =
        that happened. One agent that always fails is one bad row; several, with not one good between, is a doorbell that is broken."""
        try:
            await step(agent_id)
            self._failing.clear()
            return True
        except ReadStalled:
            raise  # its due time stands: the retried tick does it (_tick_retrying)
        except Exception:
            log.exception("wake failed", extra={"agent_id": agent_id})
            self._failing.add(agent_id)
            if st := self._pending.get(agent_id):
                st.due = self._now() + 60
            return False

    async def _ring_unrung(self) -> None:
        """The net under everything above, once a minute, with no state of its own: mail for an agent (a DM, an @mention, a reply
        in its thread) that it has not received, for which no ring is on record since it was sent and none is waiting. That is
        what a restart between the send and the ring, an error while deciding, or a wait that never handed it over leaves behind.
        Not Ayman: what may ring him was judged when it was raised (TASK-244)."""
        now = self._now()
        if 0 < self._unrung_due - now <= UNRUNG_AFTER_S or self._starting():
            return  # (a clock that was set back does not switch this off until it has caught up)
        self._unrung_due = now + UNRUNG_AFTER_S
        self._unrung_failed = True  # until this look has come to its end
        if await Limits.is_paused(self.db):
            self._unrung_failed = False
            return

        def ago(seconds: float) -> str:
            at = datetime.fromtimestamp(now - seconds, UTC)
            return at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        rows = await self.db.fetchall(
            "SELECT DISTINCT a.id FROM agents a JOIN members mem ON mem.agent_id=a.id AND mem.notify != 'none'"
            " JOIN rooms r ON r.id=mem.room_id JOIN messages m ON m.room_id=mem.room_id AND m.seq > mem.last_read_seq"
            " WHERE a.id != :owner AND a.revoked_at IS NULL"
            " AND CASE WHEN json_valid(a.wake) THEN json_extract(a.wake, '$.type') END IN (SELECT value FROM json_each(:kinds))"
            " AND m.created_at > :since AND m.created_at <= :due AND m.sender_id != a.id"
            " AND (m.expires_at IS NULL OR m.expires_at > :now)"
            " AND NOT EXISTS (SELECT 1 FROM wake_held h WHERE h.agent_id=a.id)"
            " AND NOT EXISTS (SELECT 1 FROM wake_log w WHERE w.agent_id=a.id AND w.at >= m.created_at AND w.type != :skipped"
            # a ring that was on its way when the hub stopped never got its answer: nobody knows whether it arrived, so it is
            # sent again where a second one is only a second nudge, and never where it would start a second session
            " AND NOT (COALESCE(w.error, '')=:pending AND w.at <= :stale AND w.type IN (SELECT value FROM json_each(:again))))"
            f" AND {addressed.addressed_sql('a.id')} AND NOT {addressed.cc_sql('a.id')}"
            f" AND {quota.NOT_HELD_SQL.replace(':me', 'a.id')} AND {notices.rings_sql('a.id')}"
            f" AND NOT {received.received_sql('a.id')}",
            {
                "owner": OWNER_ID,
                "kinds": json.dumps(sorted(set(WAKE_TYPES) - NOOP_TYPES)),
                "since": ago(UNRUNG_LOOKBACK_S),
                "due": ago(UNRUNG_AFTER_S),
                "now": ago(0),
                "skipped": SUPPRESSED,
                "pending": WAKE_PENDING,
                "again": json.dumps(sorted(t for t, k in KINDS.items() if k.again)),
                "stale": ago(RESULT_TIMEOUT_S + 1),
            },
        )
        for r in rows:
            if not await rules.hold_wake(self.db, r["id"]):
                await self.wake_unread(r["id"])
        self._unrung_failed = False

    async def _fire_due(self, agent_id: str) -> None:
        """Send what waits for this agent, if it may go now."""
        # deciding is one at a time per agent (a message, the clock and a request can all ask at the same moment): whoever takes the
        # waiting wake out has it alone. The sending itself is not under the lock.
        fired = self._last_fired.get(agent_id)
        async with self._deciding.setdefault(agent_id, asyncio.Lock()):
            st = self._pending.get(agent_id)
            if st is None or st.count == 0:
                return
            last = self._last_fired.get(agent_id)
            if last is not None and last != fired:  # one went while this one waited its turn
                st.due = max(st.due, last + DEFAULT_INTERVAL_S)
            if st.due > self._now() or await self._in_line(agent_id, st):
                await self._keep_waiting(agent_id, st, st.due)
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
            if await signed_out.holds(self.db, agent_id, self._now()):
                # every ring would be one more failed turn: kept, and released by its first turn that works
                self._pending.pop(agent_id, None)
                await self._hold(agent_id, st, self._now() + signed_out.RECHECK_S)
                await self._skip(agent_id, "signed_out")
                return
            if wake.get("type") == "tmux" and await self._busy(agent_id):
                # typing into a working pane would merge into what it is doing: kept, and sent once it is idle
                self._pending.pop(agent_id, None)
                await self._hold(agent_id, st, self._now() + BUSY_RECHECK_S)
                await self._skip(agent_id, "busy")
                return
            slot = await self._reserve(agent_id, wake["type"], summary_text(st.count, st.rooms))
            if not isinstance(slot, _Slot):
                st.due = slot + 3600  # the oldest wake leaves the window then
                if st.capped_logged_until <= self._now():  # one log row per window, not per message
                    st.capped_logged_until = st.due
                    await self._log(
                        agent_id,
                        SUPPRESSED,
                        f"cap of {self.max_per_hour}/hour reached",
                        ok=False,
                        error="cap_reached",
                    )
                    log.warning("wake cap reached", extra={"agent_id": agent_id})
                await self._keep_waiting(agent_id, st, st.due)
                return
            # looked at again right before it goes: they may have started since the first look
            if await self._in_quiet_hours(agent_id, wake, st) or (
                agent_id == OWNER_ID and attention.ON and await self._owner_quiet(st)
            ):
                await self._give_back(slot)
                return
            self._pending.pop(agent_id, None)
            if st.count == len(st.seqs) and await reminders.all_out_of_date(self.db, st.seqs):
                await self._give_back(slot)  # the cards it asked about need nothing any more
                return
            self._last_fired[agent_id] = self._now()
        try:
            sent = await self._send(agent_id, wake, a["machine"], st.count, st.rooms, st, slot)
        except BaseException:  # the hub is being stopped, or the database did not answer: whether it went out is not on record
            if KINDS[wake["type"]].again:
                await self._keep_waiting(agent_id, st, self._now() + 60)
            raise
        if sent.wait is not None:
            await self._try_later(agent_id, wake["type"], st, sent)

    async def _try_later(
        self,
        agent_id: str,
        wtype: str,
        st: _Pending,
        sent: Sent,
        waits: tuple[float, ...] = SEND_RETRY_S,
    ) -> None:
        """A send that did not arrive for a passing reason waits in wake_held and is judged again when due (_look_again): it goes
        while its mail is unread. Not for a type where a second ring starts a second session, unless this one surely did nothing."""
        did_nothing = sent.error == NODE_OFFLINE or (sent.error or "").startswith(
            ("pane_", "cloud_")
        )
        if not KINDS[wtype].again and not did_nothing:
            return
        wait = max(waits[min(st.fails, len(waits) - 1)], sent.wait or 0.0)
        st.fails += 1
        if sent.wait:
            st.not_before = self._now() + sent.wait
        await self._keep_waiting(agent_id, st, self._now() + wait)

    async def _in_quiet_hours(self, agent_id: str, wake: dict[str, Any], st: _Pending) -> bool:
        """Its own quiet hours are on: the wake waits (one coalesced wake when they end)."""
        quiet, ends = quiet_state(wake.get("quiet_hours"), self._clock(), self.default_tz)
        if not quiet or ends is None:
            return False
        await self._skip(agent_id, "quiet_hours")
        await self._keep_waiting(agent_id, st, ends.timestamp())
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
                await self._keep_waiting(OWNER_ID, st, until.timestamp())
        return True

    async def _keep_waiting(self, agent_id: str, st: _Pending, due: float) -> None:
        """A wake that has to wait, for whatever reason, waits in the database and nowhere else: a hub restart cannot lose it."""
        if self._pending.get(agent_id) is st:
            del self._pending[agent_id]
        await self._hold(agent_id, st, due)

    async def _recent_wakes(self, agent_id: str) -> list[float]:
        """When the wakes that count for the hourly cap went out. A decision is made on it inside `_reserve` only."""
        since = (self._clock() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        rows = await self.db.fetchall(
            "SELECT at FROM wake_log WHERE agent_id = ? AND at > ? AND type != ? ORDER BY at",
            (agent_id, since, SUPPRESSED),
        )
        return [datetime.fromisoformat(r["at"].replace("Z", "+00:00")).timestamp() for r in rows]

    async def _reserve(self, agent_id: str, wtype: str, reason: str) -> _Slot | float:
        """The place of one ring under the caps: counted and taken in ONE transaction, BEFORE anything leaves the hub, so two at
        the same moment cannot both have the last one. The row says `pending` until `_answered` says how it ended. A float = the
        hourly cap is reached, and when its oldest wake went out. For a mail also: its number today, and whether the day is full (a
        mail still on its way counts: it may arrive)."""
        now = self._clock()

        def stamp(at: datetime) -> str:
            return at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

        slot = _Slot(new_id())
        mails = (
            "SELECT COUNT(*) AS n FROM wake_log WHERE agent_id=? AND type='email'"
            " AND (ok=1 OR error=?) AND at"
        )
        async with self.db.write() as c:
            recent = await self._recent_wakes(agent_id)
            if len(recent) >= self.max_per_hour:
                return recent[0]
            if wtype in EMAIL_TYPES:
                day = await self.db.fetchone(
                    f"{mails} > ?", (agent_id, WAKE_PENDING, stamp(now - timedelta(hours=24)))
                )
                today = await self.db.fetchone(
                    f"{mails} >= ?",
                    (agent_id, WAKE_PENDING, now.strftime("%Y-%m-%dT00:00:00.000Z")),
                )
                assert day is not None and today is not None  # aggregates always return a row
                slot = _Slot(slot.wid, today["n"] + 1, day["n"] >= self.policy.email.daily_cap)
            await c.execute(
                "INSERT INTO wake_log(id, agent_id, type, reason, at, ok, error) VALUES (?,?,?,?,?,0,?)",
                (slot.wid, agent_id, wtype, reason, stamp(now), WAKE_PENDING),
            )
        return slot

    async def _give_back(self, slot: _Slot) -> None:
        """Nothing goes out after all."""
        async with self.db.write() as c:
            await c.execute("DELETE FROM wake_log WHERE id=?", (slot.wid,))

    # ---- delivery --------------------------------------------------------------------------
    async def _send(
        self,
        agent_id: str,
        wake: dict[str, Any],
        machine: str | None,
        count: int,
        rooms: Counter[str],
        st: _Pending,
        slot: _Slot,
    ) -> Sent:
        """Its row in wake_log is there already (_reserve), so a hub that stops half way never starts a second session for the same
        mail; every way out of here says on it how the send ended."""
        wtype = wake["type"]
        text = summary_text(count, rooms)
        wid = slot.wid
        if st.room:
            await self._open_window(agent_id, wid)
        if wtype in GITHUB_TYPES:
            return await self._github_wake(agent_id, wake["target"], count, rooms, st, wid)
        if wtype in WEBHOOK_TYPES:
            return await self._webhook_wake(agent_id, wake["target"], st, wid)
        if wtype in EMAIL_TYPES:
            return await self._email_wake(agent_id, wake["target"], st, slot)
        if wtype in UNSUPPORTED_TYPES or (wtype == "codex" and not CODEX_ON):
            # (codex: configured while it was on)
            sent = Sent(False, "unsupported_type" if wtype in UNSUPPORTED_TYPES else "codex_off")
            await self._answered(wid, False, sent.error)
            return sent
        if wtype in CLOUD_WAKES and not await cloud_members.may_ring(self.db, agent_id):
            await self._answered(wid, False, "not_a_member")
            return Sent(False, "not_a_member")
        if wtype == "cloud_session" and not await cloud.enabled(self.db):
            await self._answered(wid, False, "cloud_off")
            return Sent(False, "cloud_off")
        if wtype == "routine":
            if sid := await cloud.follow_up_to(self.db, agent_id, self._clock()):
                node = await cloud.node(self.db)
                if self.notifier.is_listening(node):  # into the running session, not a second one
                    wake, wtype, machine = (
                        {"type": "cloud_session", "target": {"session_id": sid}},
                        "cloud_session",
                        node[5:],
                    )
            if wtype == "routine" and (why := await cloud.may_start(self.db, self._clock())):
                await self._answered(wid, False, why)
                return Sent(False, why, cloud.TRY_AGAIN_S)  # kept: it goes when a session has ended
        if wtype in NODE_TYPES:
            node_id = f"node-{machine}" if machine else None
            if node_id is None or not self.notifier.is_listening(node_id):
                sent = Sent(False, NODE_OFFLINE, 0.0) if node_id else Sent(False, "no_machine")
                await self._answered(wid, False, sent.error)
                return sent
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
            self._awaiting[wid] = _Await(
                agent_id, node_id, self._now() + RESULT_TIMEOUT_S, st, wtype
            )
            await self.notifier.emit("wake_request", data, [node_id])
            return Sent(True)  # handed over; the node's answer decides (_finish)
        sent = await self._http_wake(wtype, wake["target"], text)
        if wtype == "routine" and sent.ok:
            try:
                await cloud.record_start(self.db, agent_id, sent.body, self._clock())
            except (
                Exception
            ):  # the session started: that it is not on record is no reason to start another
                log.exception("cloud session not recorded", extra={"agent_id": agent_id})
        try:
            await self._answered(wid, sent.ok, sent.error)
        except (
            Exception
        ):  # it went out: that its answer is not on record is no reason to send it again
            log.exception("wake answer not recorded", extra={"agent_id": agent_id})
        if not sent.ok and (sent.wait is None or not KINDS[wtype].again):
            await self._owner_alert(
                f"Pushes to your phone are refused ({sent.error}): check the ntfy topic, its token and HUB_WAKE_HTTP_HOSTS."
                if agent_id == OWNER_ID
                else f"Doorbell for {owner_label(agent_id, agent_id)} failed ({sent.error}): the {wtype} call to "
                f"{urlparse(str(wake['target'].get('url'))).hostname} was not accepted. "
                "Check the address, its token and HUB_WAKE_HTTP_HOSTS.",
                "doorbell_failed",
                (agent_id, str(sent.error)),
            )
        return sent

    @staticmethod
    def _worth_telling(sent: Sent, st: _Pending | None) -> bool:
        """A refusal is told (at most hourly per agent and reason); a passing error once, not again at each of its retries."""
        return sent.wait is None or st is None or st.fails == 0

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

    async def _post_comment(self, target: dict[str, Any], text: str) -> Sent:
        """One content-free PR comment (gh token, then Keychain)."""
        try:
            repo, pr = str(target["repo"]), int(target["pr"])
            if not _REPO.fullmatch(repo) or pr <= 0:
                raise ValueError
        except (KeyError, ValueError, TypeError):
            return Sent(False, "bad_target")
        token = await self._github_token()
        if not token:
            return Sent(False, "no_token")
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            r = await client.post(
                f"https://api.github.com/repos/{repo}/issues/{pr}/comments",
                json={"body": text},
                headers=self._github_headers(token),
            )
        except httpx.HTTPError:
            return NO_ANSWER
        finally:
            if self._http is None:
                await client.aclose()
        return answer(r, self._clock())

    async def _github_wake(
        self,
        agent_id: str,
        target: dict[str, Any],
        count: int,
        rooms: Counter[str],
        st: _Pending,
        wid: str,
    ) -> Sent:
        name = str(target.get("name") or agent_id)
        if target.get("label_mode") == "on":
            ok, error = await self._ring_label(target)
            if ok:
                await self._answered(wid, True, None, "label")
                await self._note_ring(agent_id, st)
                return Sent(True)
            # the comment below is this ring; the failed try is logged and does not count toward the cap
            log.warning("label ring failed", extra={"agent_id": agent_id, "error": error})
            await self._log(agent_id, SUPPRESSED, "label ring failed", ok=False, error=error)
        text = self.github_text(name, count, rooms, st.senders)
        sent = await self._post_comment(target, text)
        error = sent.error
        await self._answered(wid, sent.ok, error, text)
        if sent.ok:
            await self._note_ring(agent_id, st)
        elif self._worth_telling(sent, st):
            await self._owner_alert(
                f"Doorbell for {owner_label(agent_id, name)} failed ({error}): the GitHub PR comment on "
                f"{target.get('repo')}#{target.get('pr')} was not posted. "
                + (
                    "Store a GitHub token in the Keychain item agent-hub-github."
                    if error == "no_token"
                    else "Check the token, the repo and the PR number."
                    if sent.wait is None
                    else "It is tried again."
                ),
                "doorbell_failed",
                (agent_id, str(error)),
            )
        return sent

    async def _webhook_wake(
        self,
        agent_id: str,
        target: dict[str, Any],
        st: _Pending | None,
        wid: str,
        retry: int = 0,
    ) -> Sent:
        """One content-free POST (MUSE-HUB). Same ring/lapse bookkeeping as github_comment; a failure is logged and told to the owner."""
        text = WEBHOOK_BODY["message"]
        sent = await self._http_wake("webhook", target, text)
        error = sent.error
        await self._answered(wid, sent.ok, error, f"{RETRY} {retry}" if retry else text)
        if sent.ok:
            await self._note_ring(agent_id, st, retry=retry)
        elif self._worth_telling(sent, st):
            await self._owner_alert(
                f"Doorbell for {owner_label(agent_id, agent_id)} failed ({error}): the webhook POST to "
                f"{urlparse(str(target.get('url'))).hostname} was not accepted. "
                + (
                    "Store the secret in the Keychain item named in its wake target."
                    if error == "no_token"
                    else "Check the URL, the secret and the host allowlist."
                    if sent.wait is None
                    else "It is tried again."
                ),
                "doorbell_failed",
                (agent_id, str(error)),
            )
        return sent

    async def _email_wake(
        self,
        agent_id: str,
        target: dict[str, Any],
        st: _Pending | None,
        slot: _Slot,
        retry: int = 0,
    ) -> Sent:
        """One content-free mail (EMAIL-RING). Same ring/lapse bookkeeping as github_comment, but no reminder mail: a second mail
        would start a second run, so a lapse goes straight to the alert."""
        error: str | None = None
        at = self._clock()
        text = email_ring.subject(str(target.get("name", agent_id)), at, slot.number)
        try:
            to = self.policy.email.check(
                target
            )  # configured AND again when sent: the env may have changed
            name = str(target["name"])
        except (ValueError, KeyError):
            to, name, error = "", "", email_ring.E_CONFIG
        if error is None and await Limits.is_paused(self.db):
            error = email_ring.E_PAUSED  # the global pause: nothing is sent while it lasts
        if error is None and slot.day_full:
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
                    self._mailer, self.policy.email.sender, to, name, str(password), at, slot.number
                )
            except (
                Exception
            ) as e:  # reduced to a class at once: an SMTP error text can carry the login
                error = email_ring.classify(e)
                if error == email_ring.E_AUTH:
                    await self._block_auth(fingerprint)
        password = None
        await self._answered(slot.wid, error is None, error, f"{RETRY} {retry}" if retry else text)
        await self._email_audit(agent_id, error)
        sent = Sent(error is None, error, 0.0 if error in email_ring.PASSING else None)
        if error is None:
            await self._note_ring(agent_id, st, retry=retry)
        elif error not in (
            email_ring.E_PAUSED,
            email_ring.E_AUTH_BLOCKED,
        ) and self._worth_telling(sent, st):
            # (a pause is the owner's choice; a blocked login was alerted once)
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
        return sent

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
        self, text: str, alert: str, key: tuple[str, str], event: bool = True
    ) -> None:
        """One line to Ayman (it names agents and repos; the console's Needs-you lists it). The same (agent, reason) is not said
        again within 6 hours, and then with how often it happened (say_once)."""
        at = self._clock()
        ts = at.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        seq = None
        try:
            async with self.db.write() as c:
                said = await say_once.bad(c, "doorbell", ":".join(key), at, event=event)
                if said.tell:
                    seq = await system_posts.dispatch_owner(
                        c,
                        text + say_once.often(said),
                        {"alert": alert, "agent": key[0]},
                        at=ts,
                        cls=attention.REPORT,
                    )
            await system_posts.published(self.notifier, system_posts.OWNER_ROOM, seq)
        except Exception:  # never fail the wake loop over an alert
            log.exception("owner alert failed")

    async def _has_read(self, agent_id: str, ring: _Ring) -> bool:
        """Everything it rang for has been received, or needs nothing any more. A sign of life is not that: see `_beat`."""
        if not (about := ring.about()):  # it named no message: a sign of life is all there can be
            return await self._beat(agent_id) > ring.at
        return not await received.still_open(self.db, agent_id, about)

    async def _beat(self, agent_id: str) -> float:
        """When the agent last did anything on the hub. After a ring this is proof that it lives and its doorbell works, so there is
        no reminder and no lapse alert for that ring. It says nothing about its mail: retries go on until that is received, and
        the unread alarm judges it."""
        hb = await self.db.fetchone(
            "SELECT heartbeat_at FROM presence WHERE agent_id=?", (agent_id,)
        )
        if hb is None or not hb["heartbeat_at"]:
            return 0.0
        return datetime.fromisoformat(hb["heartbeat_at"].replace("Z", "+00:00")).timestamp()

    async def _note_ring(self, agent_id: str, st: _Pending | None, retry: int = 0) -> None:
        """A ring went out: start (or extend) the episode the lapse alert and the retry watch. A retry never clears its own mark."""
        await (
            self._load_lapses()
        )  # a lapsed agent is tracked too: its newer rings are retried (no second alert)
        now = self._now()
        marks = dict(st.marks) if st else {}
        seqs = list(st.seqs) if st else []
        prev = self._rings.get(agent_id)
        if prev is None:
            self._rings[agent_id] = _Ring(now, marks, last=now, anchor=now, seqs=seqs)
        else:
            prev.seqs = sorted({*prev.about(), *seqs})[-MAX_SEQS:]
            prev.marks.update(marks)
            prev.last = now
            if not retry:  # a newer ring restarts the schedule
                prev.anchor, prev.retries = now, 0
        await self._save_lapses()

    async def _load_lapses(self) -> None:
        """Restore rings and lapses a restart would otherwise forget (once per process)."""
        async with (
            self._loading
        ):  # nobody goes on (and saves) while another is still reading what was kept
            if self._lapse_loaded:
                return
            row = await self.db.fetchone("SELECT value FROM hub_state WHERE key='wake_rings'")
            self._restore(row)
            self._lapse_loaded = True

    def _restore(self, row: Any) -> None:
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
                            [int(x) for x in r.get("seqs") or []],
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
                        "seqs": r.seqs,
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
                {a: (r.at, r.rerung, r.retries) for a, r in self._rings.items()},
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
            text = WEBHOOK_BODY["message"]
            sent = await self._http_wake("webhook", target, text)
        else:
            sent = await self._post_comment(target, text)
        kind = "webhook" if wtype in WEBHOOK_TYPES else "github_comment"
        await self._log(agent_id, kind, text, ok=sent.ok, error=sent.error, wid=new_id())

    async def _unread(self, agent_id: str, ring: _Ring) -> int:
        return len(await received.still_open(self.db, agent_id, ring.about()))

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
        slot = await self._reserve(agent_id, wtype, f"{RETRY} {ring.retries + 1}")
        if not isinstance(slot, _Slot):
            return False  # the hourly cap
        ring.retries += 1
        n = ring.retries
        if wtype in EMAIL_TYPES:
            await self._email_wake(agent_id, target, None, slot, retry=n)
        elif wtype in WEBHOOK_TYPES:
            await self._webhook_wake(agent_id, target, None, slot.wid, retry=n)
        else:
            unread = await self._unread(agent_id, ring)
            name = str(target.get("name") or agent_id)
            stamp = self._clock().strftime("%H:%M:%S")
            text = f"hub: retry - {max(unread, 1)} unread message(s) for {name} (ring {stamp} UTC). Read your hub inbox."
            sent = await self._post_comment(target, text)
            await self._answered(slot.wid, sent.ok, sent.error)
            if sent.ok:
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
            if await self._beat(agent_id) > ring.at or await self._has_read(agent_id, ring):
                del self._lapsed[
                    agent_id
                ]  # it read, or did anything at all: the doorbell works again
            elif await say_once.waits(
                self.db, "doorbell", f"{agent_id}:lapsed", self._clock()
            ) and not await rules.hold_wake(self.db, agent_id):
                await self._tell_lapse(agent_id, again=True)
        for agent_id, ring in list(self._rings.items()):
            if await self._has_read(agent_id, ring):
                del self._rings[agent_id]
                continue
            if await rules.hold_wake(self.db, agent_id):
                continue  # quiet: no reminder (it would wake it) and no alarm that it has not read; both wait
            beat, last = await self._beat(agent_id), ring.last or ring.at
            if (
                beat > last
            ):  # it lives: the clock of the lapse alert starts again; only the retries are left
                if ring.at <= last:
                    ring.at, ring.rerung = beat, None
                if ring.retries >= len(self.retry_schedule):
                    del self._rings[agent_id]
                    continue
            if (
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
                await self._tell_lapse(agent_id)

    async def _tell_lapse(self, agent_id: str, again: bool = False) -> None:
        """One line to Ayman. `again`: the same lapse still lasts, and one inside his 6 quiet hours is told when they are over."""
        if (await unread.outages(self.db)).get(agent_id, {}).get("alerted"):
            return  # UNREAD-ALARM already told Ayman of this silence
        row = await self.db.fetchone("SELECT wake, inbox_to FROM agents WHERE id=?", (agent_id,))
        if row and row["inbox_to"]:
            return  # SEND-ONLY-FORWARD: another agent reads for it, and is watched itself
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
            event=not again,
        )

    async def _http_wake(self, wtype: str, target: dict[str, Any], text: str) -> Sent:
        if code := await _refused(wtype, target, self.policy, self._resolve):
            return Sent(False, code, 0.0 if code == "dns_error" else None)
        url = target["url"]  # redirects are never followed
        client = self._http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S, follow_redirects=False)
        try:
            if wtype == "webhook":
                token = await asyncio.to_thread(self._secret, target["token_item"])
                if not token:
                    return Sent(False, "no_token")
                # the body is the fixed doorbell text; there is no idempotency key: a second POST is only a second nudge
                r = await client.post(
                    url, json=WEBHOOK_BODY, headers={"Authorization": f"Bearer {token}"}
                )
            elif wtype == "ntfy":
                headers = {"Title": "Agent Hub", "Priority": "default"}
                if "token_item" in target:  # a protected topic: ntfy access token (Bearer tk_...)
                    token = await asyncio.to_thread(self._secret, target["token_item"])
                    if not token:
                        return Sent(False, "no_token")
                    headers["Authorization"] = f"Bearer {token}"
                r = await client.post(url, content=text.encode(), headers=headers)
            else:
                token = await asyncio.to_thread(self._secret, target["token_item"])
                if not token:
                    return Sent(False, "no_token")
                # POST .../fire with the per-routine token; `text` is freeform, wrapped by Claude Code as
                # untrusted data (we only ever send the content-free summary). No idempotency key:
                # a retry would start a second session, so a failed fire is logged, never retried.
                r = await client.post(
                    url,
                    json={"text": text},
                    headers={"Authorization": f"Bearer {token}", **ROUTINE_HEADERS},
                )
        except httpx.HTTPError:
            return NO_ANSWER
        finally:
            if self._http is None:
                await client.aclose()
        sent = answer(r, self._clock())
        if wtype == "routine" and sent.ok:
            with contextlib.suppress(ValueError):
                sent = sent._replace(body=r.json())
        return sent

    async def fire_cloud(self, agent_id: str, text: str) -> Sent:
        """One start of this agent's saved task, for hub.teams.cloud. `text` is ids only (ADR 0008)."""
        if await Limits.is_paused(self.db):
            return Sent(False, "hub_paused")
        if not await cloud_members.may_ring(self.db, agent_id):
            return Sent(False, "not_a_member")
        if await cloud_members.rests(self.db, agent_id):
            return Sent(False, "team_paused")
        if await rules.is_quiet(
            self.db, agent_id
        ):  # refused, not kept: whoever asked is told, and can ask again
            return Sent(False, "quiet_rule")
        row = await self.db.fetchone(
            "SELECT wake FROM agents WHERE id=? AND revoked_at IS NULL", (agent_id,)
        )
        wake = json.loads(row["wake"]) if row and row["wake"] else {}
        if wake.get("type") != "routine":
            return Sent(False, "no_saved_task")
        return await self._http_wake("routine", wake["target"], text)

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
        await self._finish(wid, waiting, ok=ok, error=None if ok else (err or "failed"))
        return True

    async def _answered(
        self, wid: str, ok: bool, error: str | None, reason: str | None = None
    ) -> None:
        """How the ring of row `wid` ended (`reason`: what it said, when that was not known before it went)."""
        async with self.db.write() as c:
            await c.execute(
                "UPDATE wake_log SET ok=?, error=?, reason=COALESCE(?, reason) WHERE id=?",
                (int(ok), error, reason, wid),
            )

    async def _finish(self, wid: str, a: _Await, *, ok: bool, error: str | None) -> None:
        if error == CODEX_AUTH_REJECTED:
            await self._codex_refused(wid)
            return
        await self._answered(wid, ok, error)
        if error == "unknown_session" and a.wtype == "tmux":
            await self._lost_session(a.agent_id)
        if a.wtype == "cloud_session" and not ok:
            await cloud.drop(self.db, a.agent_id)
        if error and error.startswith("pane_") and error != "pane_not_found":
            # TEAM-WAKE-FROM-START: hub-node did not type (a dialog, a half-written line, a turn in progress). A dialog may be
            # answered hours later: looked at again for as long as its mail is unread
            await self._try_later(a.agent_id, a.wtype, a.st, Sent(False, error, 0.0), PANE_RETRY_S)
        elif error == "no_result":
            await self._try_later(a.agent_id, a.wtype, a.st, Sent(False, error, 0.0))

    async def _lost_session(self, agent_id: str) -> None:
        """E4: the node has no record of the session the ring points at. Twice in a row since the target was registered = it is
        gone. The wake is taken away (`repair_targets`), so the sender hears that the agent cannot be rung, and the host of a
        running member registers its present session (the member report's `no_wake`). Without the switch: only written down.
        It is a wake change like any other, so the locked rules are looked at: one that would fall away keeps the target."""
        action = "wake.target_dropped" if self.repair_targets else "wake.target_would_drop"
        try:
            async with rule_locks.guarded_agent_write(
                self.db, "system", agent_id, "dropping a wake target that is gone"
            ) as c:
                async with c.execute("SELECT wake FROM agents WHERE id=?", (agent_id,)) as cur:
                    row = await cur.fetchone()
                if row is None or not row["wake"]:
                    return
                async with c.execute(
                    "SELECT MAX(at) AS at FROM audit_log WHERE action='agent.wake' AND (agent_id=? OR target=?)",
                    (agent_id, agent_id),
                ) as cur:
                    set_at = await cur.fetchone()
                since = (set_at["at"] if set_at else None) or ""
                async with c.execute(
                    "SELECT error FROM wake_log WHERE agent_id=? AND type='tmux' AND at>=? ORDER BY at DESC, rowid DESC LIMIT 2",
                    (agent_id, since),
                ) as cur:
                    if [r["error"] for r in await cur.fetchall()] != ["unknown_session"] * 2:
                        return
                if self.repair_targets:
                    await c.execute("UPDATE agents SET wake=NULL WHERE id=?", (agent_id,))
                else:  # said once for one registration
                    async with c.execute(
                        "SELECT 1 FROM audit_log WHERE action=? AND target=? AND at>=?",
                        (action, agent_id, since),
                    ) as cur:
                        if await cur.fetchone():
                            return
                await audit(c, "system", action, agent_id, {"why": "unknown_session"})
        except HubError as e:
            log.warning("%s: the wake target is kept: %s", agent_id, e)
            return
        log.warning("%s: %s", action, agent_id)

    async def _codex_refused(self, wid: str) -> None:
        """W2-3: a Codex app-server turned the node's token away: only Ayman can fix that. Fixed words and the agent id,
        once an hour per agent: the answer is written and the others are looked at in ONE transaction, so of two at the same moment
        exactly one is told."""
        async with self.db.write() as c:
            row = await self.db.fetchone("SELECT agent_id, at FROM wake_log WHERE id=?", (wid,))
            if row is None:
                return
            agent = row["agent_id"]
            earlier = await self.db.fetchone(
                "SELECT 1 FROM wake_log WHERE agent_id=? AND error=? AND id != ? AND julianday(at) > julianday(?) - 1.0/24",
                (agent, CODEX_AUTH_REJECTED, wid, row["at"]),
            )
            await c.execute(
                "UPDATE wake_log SET ok=0, error=? WHERE id=?", (CODEX_AUTH_REJECTED, wid)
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
    async def _tick_retrying(self) -> bool:
        """One tick; one that a stalled read cut short runs again at once, not a second later. False = it was not a good pass."""
        for again in (True, False):
            try:
                return await self.tick()
            except ReadStalled:
                log.exception("wake tick failed%s", ", retrying at once" if again else "")
                if again:
                    continue
            except Exception:
                log.exception("wake tick failed")
            break
        return False

    async def _decide(self, seq: int) -> None:
        """`on_message` for the loop (alive.Rows catches and counts what fails): an error costs this message's rings for now
        (_ring_unrung finds its direct mail), never the loop, and never silently."""
        try:
            await self.on_message(seq)
        except Exception:
            mid = None
            with contextlib.suppress(Exception):
                row = await self.db.fetchone("SELECT id FROM messages WHERE seq=?", (seq,))
                mid = row["id"] if row else None
            log.exception("no ring decided for a message", extra={"seq": seq, "message_id": mid})
            raise

    async def run(self) -> None:
        """Consume every committed message (the notifier tap) and tick once a second."""
        top = await self.db.fetchone("SELECT COALESCE(MAX(seq), 0) AS s FROM messages")
        self._last_seq = top["s"] if top else 0  # never wake for history
        self._settled_at = self._now() + LIVE_GRACE_S
        await self.after_a_stop()
        tap, rows = self.notifier.tap(maxsize=5000), alive.Rows()
        try:
            while True:
                try:
                    _type, data = await asyncio.wait_for(tap.queue.get(), 1.0)
                    seq = int(data["seq"])
                    if seq > self._last_seq:
                        self._last_seq = seq
                    await rows.each(self._decide(seq))
                except TimeoutError:
                    pass
                if (
                    tap.overflowed and tap.queue.empty()
                ):  # events were dropped: catch up from the db
                    tap.overflowed = False
                    missed = await self.db.fetchall(
                        "SELECT seq FROM messages WHERE seq > ? ORDER BY seq LIMIT 1000",
                        (self._last_seq,),
                    )
                    for r in missed:
                        self._last_seq = r["seq"]
                        await rows.each(self._decide(r["seq"]))
                if await self._tick_retrying() and rows.well:
                    alive.beat()
        finally:
            self.notifier.untap(tap)
