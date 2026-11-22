"""Channel push: DMs and @mentions become `notifications/claude/channel` events.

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
SEEN_BACKOFF_S = 5.0  # unread-but-already-pushed messages make wait_for_message return at once
_BAD = re.compile(r"[\x00-\x1f\x7f]")


def _meta_value(value: Any, limit: int = 200) -> str:
    return _BAD.sub(" ", str(value))[:limit]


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
    sender = env.get("from") or {}
    meta = {
        "kind": "message",
        "trust": "untrusted_peer_content",
        "from_id": _meta_value(sender.get("id", "")),
        "room": _meta_value(env.get("room", "")),
        "seq": _meta_value(env.get("seq", "")),
        "id": _meta_value(env.get("id", "")),
        "hop": _meta_value(env.get("hop", 0)),
    }
    return body, meta


def parse_wait_result(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Envelopes from a `wait_for_message` tool result (structured content, else the text)."""
    if result.get("isError"):
        raise HubUnavailable("wait_for_message returned an error")
    data = result.get("structuredContent")
    if data is None:
        for block in result.get("content") or []:
            if block.get("type") == "text":
                try:
                    data = json.loads(block["text"])
                except ValueError:
                    data = None
                break
    msgs = (data or {}).get("messages") if isinstance(data, dict) else None
    return [m for m in msgs or [] if isinstance(m, dict) and "id" in m]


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
                f"{n} more hub messages are waiting; call read_inbox to see them.",
                {"kind": "overflow", "type": "overflow", "count": str(n)},
            )
        return new

    async def run(self) -> None:
        await self.server.initialized.wait()
        delay = 1.0
        while True:
            try:
                if self.me is None:
                    who = await self.link.call_tool("whoami", {}, wait_s=self.settings.token_wait_s)
                    data = who.get("structuredContent") or {}
                    self.me = data.get("id") if isinstance(data, dict) else None
                    if self.me is None:
                        for block in who.get("content") or []:
                            with_text = block.get("text") if block.get("type") == "text" else None
                            if with_text:
                                self.me = json.loads(with_text).get("id")
                                break
                result = await self.link.call_tool(
                    "wait_for_message",
                    {"timeout_s": self.settings.wait_s, "mentions_only": True, "mark_read": False},
                    wait_s=self.settings.token_wait_s,
                )
                envs = parse_wait_result(result)
                delay = 1.0
                new = await self.push_batch(envs)
                if envs and new == 0:
                    await self.sleep(
                        SEEN_BACKOFF_S
                    )  # nothing new: don't spin on the unread backlog
            except HubUnavailable:
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error("push loop error", extra={"error": type(e).__name__})
                await self.sleep(delay)
                delay = min(delay * 2, 30.0)
