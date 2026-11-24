"""In-process message-commit notifier (contract: wip/contract-notify.md).

`publish` is called AFTER a message's write transaction commits. Long-polls, streams (TASK-007)
and the wake dispatcher (Phase 3) hang off it. It carries no content: only room and seq.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import defaultdict
from typing import Any

from fastapi import Request

Event = tuple[str, dict[str, Any]]  # (type, data): message | presence | task_update | member_*


class Subscription:
    """One push stream's queue. If it ever overflows the stream must resync: events were lost."""

    def __init__(self, agent_id: str, tier: str, maxsize: int) -> None:
        self.agent_id, self.tier = agent_id, tier
        self.queue: asyncio.Queue[Event] = asyncio.Queue(maxsize)
        self.overflowed = False

    def offer(self, event: Event) -> None:
        if self.overflowed:
            return
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.overflowed = True


class Notifier:
    def __init__(self) -> None:
        self._latest: dict[str, int] = {}
        self._waiters: dict[str, set[asyncio.Event]] = defaultdict(set)
        self._subs: dict[str, set[Subscription]] = defaultdict(set)
        self._taps: set[Subscription] = set()
        self._pokes: set[str] = set()
        self._rtaps: set[Subscription] = (
            set()
        )  # reaction events for the dashboard only (the message taps feed wakes: never mix)

    def is_listening(self, agent_id: str) -> bool:
        """A push stream or a long-poll is open for this agent right now."""
        return bool(self._subs.get(agent_id) or self._waiters.get(agent_id))

    def latest(self, agent_id: str) -> int:
        """Highest seq published to this agent since process start (0 if none)."""
        return self._latest.get(agent_id, 0)

    async def publish(self, room_id: str, seq: int, recipient_ids: list[str]) -> None:
        for agent_id in recipient_ids:
            if seq > self._latest.get(agent_id, 0):
                self._latest[agent_id] = seq
            for ev in self._waiters.get(agent_id, ()):
                ev.set()
        for tap in self._taps:
            tap.offer(("message", {"room_id": room_id, "seq": seq}))
        await self.emit("message", {"room_id": room_id, "seq": seq}, recipient_ids)

    async def emit(
        self,
        type_: str,
        data: dict[str, Any],
        recipient_ids: list[str] | None,
        tiers: frozenset[str] | None = None,
    ) -> None:
        """Push an event to subscribed streams. `None` = every subscriber (broadcast), optionally
        limited to subscribers of the given trust tiers.

        Events carry ids only (no message content); the stream layer fetches content with a
        membership check at delivery time. A subscriber whose queue is full is flagged
        `overflowed` (never silently dropped): its stream sends `resync` and closes.
        """
        targets = list(self._subs) if recipient_ids is None else recipient_ids
        for agent_id in targets:
            for sub in self._subs.get(agent_id, ()):
                if tiers is None or sub.tier in tiers:
                    sub.offer((type_, data))

    async def publish_reaction(
        self, room_id: str, event: dict[str, Any], member_ids: list[str], poke: str | None = None
    ) -> None:
        """A reaction changed (TASK-142): a `reaction` event to the room's members and to the dashboard taps. `poke` names the
        author whose long-poll should return early (it carries no seq: reactions are read from their own cursor)."""
        for tap in self._rtaps:
            tap.offer(("reaction", event))
        await self.emit("reaction", event, member_ids)
        if poke:
            self._pokes.add(poke)
            for ev in self._waiters.get(poke, ()):
                ev.set()

    def tap_reactions(self, maxsize: int = 1000) -> Subscription:
        sub = Subscription("*", "owner", maxsize)
        self._rtaps.add(sub)
        return sub

    def untap_reactions(self, sub: Subscription) -> None:
        self._rtaps.discard(sub)

    def take_poke(self, agent_id: str) -> bool:
        """True once after a reaction poked this agent (it must look at its reactions now)."""
        if agent_id in self._pokes:
            self._pokes.discard(agent_id)
            return True
        return False

    def tap(self, maxsize: int = 1000) -> Subscription:
        """Every committed message, regardless of recipients. Owner dashboard only. Overflow is
        flagged on the subscription (the feed then tells the viewer to reload)."""
        sub = Subscription("*", "owner", maxsize)
        self._taps.add(sub)
        return sub

    def untap(self, sub: Subscription) -> None:
        self._taps.discard(sub)

    async def wait(self, agent_id: str, after_seq: int, timeout: float) -> bool:  # noqa: ASYNC109
        """True as soon as something newer than `after_seq` was published to the agent."""
        if self.latest(agent_id) > after_seq:
            return True
        if timeout <= 0:
            return False
        ev = asyncio.Event()
        self._waiters[agent_id].add(ev)
        try:
            # Re-check after registering: a publish between the check and the add is not lost.
            if self.latest(agent_id) > after_seq:
                return True
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(ev.wait(), timeout)
            return self.latest(agent_id) > after_seq
        finally:
            self._waiters[agent_id].discard(ev)
            if not self._waiters[agent_id]:
                del self._waiters[agent_id]

    def subscribe(self, agent_id: str, tier: str = "local", maxsize: int = 1000) -> Subscription:
        """Caller must `unsubscribe`."""
        sub = Subscription(agent_id, tier, maxsize)
        self._subs[agent_id].add(sub)
        return sub

    def unsubscribe(self, sub: Subscription) -> None:
        self._subs[sub.agent_id].discard(sub)
        if not self._subs[sub.agent_id]:
            del self._subs[sub.agent_id]


def get_notifier(request: Request) -> Notifier:
    return request.app.state.notifier
