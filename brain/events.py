"""Optional `#brain-updates` events: "note X updated by <user>". Best effort, never raises.

Only the note title, path and the Drive user's display name are sent: never a note body or its
summary (pointers only). Disabled unless BRAIN_HUB_URL and a token file are configured.
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx

log = logging.getLogger("brain.events")
ROOM = "%23brain-updates"  # '#brain-updates', URL-encoded


class HubEvents:
    def __init__(
        self, hub_url: str, token_file: str, client: httpx.AsyncClient | None = None
    ) -> None:
        self.url = hub_url.rstrip("/")
        self.token_file = Path(token_file).expanduser()
        self._client = client or httpx.AsyncClient(timeout=5.0)

    async def note_event(self, kind: str, title: str, path: str, by: str | None) -> None:
        try:
            token = self.token_file.read_text().strip()
            who = f" by {by}" if by else ""
            body = f"note {kind}: {title}{who}"
            r = await self._client.post(
                f"{self.url}/v1/rooms/{ROOM}/messages",
                headers={"Authorization": f"Bearer {token}"},
                json={"body": body[:500], "kind": "status", "data": {"brain": {"path": path}}},
            )
            if r.status_code >= 400:
                log.warning("hub event refused: %s", r.status_code)
        except Exception:  # an event must never block or fail indexing
            log.warning("hub event failed", exc_info=True)

    async def close(self) -> None:
        await self._client.aclose()
