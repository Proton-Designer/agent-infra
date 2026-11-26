"""Optional `#brain-updates` events. Best effort, never raises.

Counts only: "indexer: 3 created, 2 updated, 1 deleted". No titles, paths, drive ids or user
names ever reach the hub from here: `#brain-updates` is readable by every hub agent (public and
external tiers included), so an event naming a note would bypass brain-mcp's domain scoping.
Disabled unless BRAIN_HUB_URL and a token file are configured.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx

from brain.auth import AuthError, read_secret_file

log = logging.getLogger("brain.events")
ROOM = "%23brain-updates"  # '#brain-updates', URL-encoded
OPS = "%23ops"  # '#ops', URL-encoded


def summary_text(created: int, updated: int, deleted: int) -> str | None:
    parts = [
        f"{n} {word}"
        for n, word in ((created, "created"), (updated, "updated"), (deleted, "deleted"))
        if n > 0
    ]
    return "indexer: " + ", ".join(parts) if parts else None


class HubEvents:
    def __init__(
        self, hub_url: str, token_file: str, client: httpx.AsyncClient | None = None
    ) -> None:
        self.url = hub_url.rstrip("/")
        self.token_file = Path(token_file).expanduser()
        self._client = client or httpx.AsyncClient(timeout=5.0)

    async def _post(self, room: str, body: str) -> None:
        try:
            token = read_secret_file(self.token_file)
            r = await self._client.post(
                f"{self.url}/v1/rooms/{room}/messages",
                headers={"Authorization": f"Bearer {token}"},
                json={"body": body[:500], "kind": "status"},
            )
            if r.status_code >= 400:
                log.warning("hub event refused: %s", r.status_code)
        except AuthError as e:
            log.warning("hub token file unusable: %s", e)
        except Exception:  # an event must never block or fail indexing
            log.warning("hub event failed", exc_info=False)

    async def batch_summary(self, created: int, updated: int, deleted: int) -> None:
        text = summary_text(created, updated, deleted)
        if text:
            await self._post(ROOM, text)

    async def alert(self, text: str) -> None:
        """An `#ops` alert (see brain/alerts.py): generic text only."""
        await self._post(OPS, text)

    async def notice(self, kind: str, week: str, numbers: dict[str, float], ids: list[str]) -> bool:
        """TASK-239: ask the hub to tell Ayman (fixed words there; numbers and ids from here). False = not delivered."""
        try:
            r = await self._client.post(
                f"{self.url}/v1/brain/notices",
                headers={"Authorization": f"Bearer {read_secret_file(self.token_file)}"},
                json={"kind": kind, "week": week, "ids": ids, **numbers},
            )
        except Exception:  # includes an unusable token file
            log.warning("hub notice failed", exc_info=False)
            return False
        if r.status_code >= 400:
            log.warning("hub notice refused: %s", r.status_code)
        return r.status_code < 400

    async def close(self) -> None:
        await self._client.aclose()
