"""Channel push: DMs and @mentions become `notifications/claude/channel` events.

Only DMs and @mentions are pushed (the hub's mentions_only filter); `notify=all` rooms and task
assignments are for read_inbox or the Stop-hook doorbell. Messages over the per-minute cap are
marked seen and summarised by one content-free overflow notice, so they are never pushed later
(read_inbox still has them). Peer text is escaped (`<`, `>`, `&`) so it can't close the
<channel> element Claude sees, and meta values carry no quotes or angle brackets.

Only runs when HUB_CHANNEL_PUSH=1 (the launcher that also passes
`--dangerously-load-development-channels server:<name>`): if Claude Code isn't listening, pushing
would be pointless, so nothing is pushed and nothing is lost. Messages are NOT marked read here
(the session may not have had channels enabled; at-least-once, dedupe by id), so the inbox,
Stop-hook doorbell and `read_inbox` keep working. Message content is never logged.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable
from typing import Any

from hub_channel.config import Settings
from hub_channel.link import HubLink, HubUnavailable
from hub_channel.server import ChannelServer

log = logging.getLogger("hub_channel.push")

MAX_CONTENT_CHARS = 20_000
SEEN_MAX = 2000
_BAD_META = re.compile(r"[\x00-\x1f\x7f\"'<>&`]")


def _meta_value(value: Any, limit: int = 200) -> str:
    """meta becomes tag ATTRIBUTES in Claude's context (docs: channels-reference): no quotes,
    angle brackets, ampersands, backticks or control characters."""
    return _BAD_META.sub(" ", str(value))[:limit].strip()


def escape_markup(text: str) -> str:
    """Neutralise `<`, `>` and `&` so peer text can never close the <channel> element or open a
    fake one. For JSON content the \\uXXXX forms keep it valid JSON that parses to the original;
    for plain text use the entities."""
    return text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")


def escape_text(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def build_event(env: dict[str, Any]) -> tuple[str, dict[str, str]]:
    """(content, meta) for one hub envelope. meta keys are identifiers (the docs silently drop
    others); the envelope travels whole as JSON so `trust` and the hub-stamped `from` survive."""
    shown = env
    body = json.dumps(shown, ensure_ascii=False)
    if len(body) > MAX_CONTENT_CHARS and shown.get("data") is not None:
        shown = {**shown, "data": {"truncated": True}}
        body = json.dumps(shown, ensure_ascii=False)
    if len(body) > MAX_CONTENT_CHARS:
        cut = dict(shown)
        cut["content"] = str(cut.get("content", ""))[: MAX_CONTENT_CHARS // 2] + " [truncated]"
        body = json.dumps(cut, ensure_ascii=False)
    body = escape_markup(body)  # after size handling; still valid JSON, no raw < > &
    sender = env.get("from") or {}
    meta = {
        "kind": "message",
        "trust": env.get("trust")
        if env.get("trust") == "owner_verified"
        else "untrusted_peer_content",
        "from_id": _meta_value(sender.get("id", "")),
        "room": _meta_value(env.get("room", "")),
        "seq": _meta_value(env.get("seq", "")),
        "id": _meta_value(env.get("id", "")),
        "hop": _meta_value(env.get("hop", 0)),
    }
    return body, meta


class Pusher:
    def __init__(
        self,
        link: HubLink,
        server: ChannelServer,
        settings: Settings,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.link, self.server, self.settings, self.clock, self.sleep = (
            link,
            server,
            settings,
            clock,
            sleep,
        )
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.pushed = deque[float]()
        self.suppressed = 0
        self.me: str | None = None
        self.react_cursor: int | None = (
            None  # TASK-142: the last reaction id seen (None = not baselined yet)
        )

    def _remember(self, mid: str) -> None:
        self.seen[mid] = None
        while len(self.seen) > SEEN_MAX:
            self.seen.popitem(last=False)

    def _allow(self) -> bool:
        now = self.clock()
        while self.pushed and self.pushed[0] <= now - 60:
            self.pushed.popleft()
        return len(self.pushed) < self.settings.max_pushes_per_min

    async def push_batch(self, envs: list[dict[str, Any]]) -> int:
        """Push new messages (not mine, not seen). Over the per-minute cap they are counted and
        summarised by one content-free overflow notice. Returns how many were new."""
        new = 0
        for env in envs:
            mid = str(env["id"])
            if mid in self.seen:
                continue
            self._remember(mid)
            new += 1
            if (env.get("from") or {}).get("id") == self.me:
                continue
            if not self._allow():
                self.suppressed += 1
                continue
            self.pushed.append(self.clock())
            content, meta = build_event(env)
            await self.server.notify_channel(content, meta)
            log.info("pushed", extra={"seq": env.get("seq"), "message_id": mid})  # ids only
        if self.suppressed and self._allow():
            self.pushed.append(self.clock())
            n, self.suppressed = self.suppressed, 0
            await self.server.notify_channel(
                escape_text(f"{n} more hub messages are waiting; call read_inbox to see them."),
                {"kind": "overflow", "type": "overflow", "count": str(n)},
            )
        return new

    async def push_reactions(self) -> int:
        """TASK-142: tell Claude when someone reacted to one of MY messages (one short event each, same cap as messages).
        The first call only records where we are (an old backlog is not pushed). A hub without the endpoint is ignored."""
        try:
            res = await self.link.reactions(self.react_cursor)
        except HubUnavailable:
            return 0
        items = [r for r in res.get("reactions", []) if isinstance(r, dict) and "id" in r]
        nxt = res.get("next_since")
        first = self.react_cursor is None
        if nxt is not None:
            self.react_cursor = max(self.react_cursor or 0, int(nxt))
        if first:
            return 0
        sent = 0
        for r in items:
            if not self._allow():
                self.suppressed += 1
                continue
            self.pushed.append(self.clock())
            body = escape_markup(json.dumps(r, ensure_ascii=False))
            meta = {
                "kind": "reaction",
                "trust": r.get("trust")
                if r.get("trust") == "owner_verified"
                else "untrusted_peer_content",
                "from_id": _meta_value(r.get("by", "")),
                "room": _meta_value(r.get("room", "")),
                "seq": _meta_value(r.get("seq", "")),
                "id": _meta_value(r.get("message_id", "")),
            }
            await self.server.notify_channel(body, meta)
            sent += 1
        return sent

    async def _baseline(self) -> int | None:
        """Skip what was already unread when the session started (SessionStart reported the
        count; pushing a backlog at once would only flood the context). Returns the cursor."""
        cursor: int | None = None
        while True:
            res = await self.link.inbox(cursor, 0, limit=100)
            msgs = [m for m in res.get("messages", []) if isinstance(m, dict) and "id" in m]
            for m in msgs:
                self._remember(str(m["id"]))
            nxt = res.get("next_since")
            if not msgs or nxt is None:
                return cursor
            cursor = int(nxt)
            if len(msgs) < 100:
                return cursor

    async def run(self) -> None:
        """Long-poll the hub with a seq cursor. `GET /v1/inbox?since=<cursor>&wait=45` only
        returns messages NEWER than the cursor, so it genuinely waits (one request per window)
        even while old unread messages sit in the inbox: no spin, no heartbeat, no audit rows."""
        await self.server.initialized.wait()
        delay = 1.0
        cursor: int | None = None
        based = False
        while True:
            try:
                if not based:
                    cursor = await self._baseline()
                    await self.push_reactions()  # records the reaction cursor (pushes nothing)
                    based = True
                    delay = 1.0
                if self.me is None:
                    who = await self.link.call_tool("whoami", {}, wait_s=self.settings.token_wait_s)
                    self.me = _whoami_id(who)
                res = await self.link.inbox(cursor, self.settings.wait_s)
                delay = 1.0  # reset only after a successful answer
                envs = [m for m in res.get("messages", []) if isinstance(m, dict) and "id" in m]
                await self.push_batch(envs)
                await self.push_reactions()
                if res.get("next_since") is not None:
                    cursor = max(cursor or 0, int(res["next_since"]))
            except HubUnavailable:
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("push loop error", extra={"error": type(e).__name__})
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)


def _whoami_id(result: dict[str, Any]) -> str | None:
    data = result.get("structuredContent")
    if isinstance(data, dict) and data.get("id"):
        return str(data["id"])
    for block in result.get("content") or []:
        if block.get("type") == "text":
            try:
                return str(json.loads(block["text"]).get("id"))
            except (ValueError, AttributeError):
                return None
    return None
