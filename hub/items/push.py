"""What the sender needs of a push channel, and nothing about which one it is. The hub's is hub/delivery/wake.py (NtfyPush)."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol


class PushError(Exception):
    """A push call that did not end in a clear yes. Its text is a short code, never a URL."""


class Unreachable(PushError):
    """Nobody answered: the rest of this pass would only wait for the same timeout."""


class Push(Protocol):
    async def ready(self) -> bool:
        """Is there anywhere to push to? False = nothing is tried, and what is queued waits."""
        ...

    async def send(self, push_id: str, text: str, at: datetime | None, critical: bool) -> None:
        """Now, or at `at`. Again with the same id before delivery = replaces it."""

    async def cancel(self, push_id: str) -> None:
        """A scheduled push never arrives. No error if there is none."""

    async def find(self, push_id: str) -> bool:
        """Did the service accept this one? Raises when it cannot be sure."""
        ...
