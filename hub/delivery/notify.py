"""In-process message-commit notifier (contract: wip/contract-notify.md).

`publish` is called AFTER a message's write transaction commits. Long-polls, streams (TASK-007)
and the wake dispatcher (Phase 3) hang off it. It carries no content: only room and seq.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import defaultdict

from fastapi import Request


class Notifier:
    def __init__(self) -> None:
        self._latest: dict[str, int] = {}
        self._waiters: dict[str, set[asyncio.Event]] = defaultdict(set)
        self._subs: dict[str, set[asyncio.Queue[tuple[str, int]]]] = defaultdict(set)

    def latest(self, agent_id: str) -> int:
        """Highest seq published to this agent since process start (0 if none)."""
        return self._latest.get(agent_id, 0)

    async def publish(self, room_id: str, seq: int, recipient_ids: list[str]) -> None:
        for agent_id in recipient_ids:
            if seq > self._latest.get(agent_id, 0):
                self._latest[agent_id] = seq
            for ev in self._waiters.get(agent_id, ()):
                ev.set()
            for q in self._subs.get(agent_id, ()):
                with contextlib.suppress(asyncio.QueueFull):
                    q.put_nowait((room_id, seq))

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

    def subscribe(self, agent_id: str, maxsize: int = 1000) -> asyncio.Queue[tuple[str, int]]:
        """Queue of (room_id, seq) for push streams. Caller must `unsubscribe`."""
        q: asyncio.Queue[tuple[str, int]] = asyncio.Queue(maxsize)
        self._subs[agent_id].add(q)
        return q

    def unsubscribe(self, agent_id: str, q: asyncio.Queue[tuple[str, int]]) -> None:
        self._subs[agent_id].discard(q)
        if not self._subs[agent_id]:
            del self._subs[agent_id]


def get_notifier(request: Request) -> Notifier:
    return request.app.state.notifier
