"""What the Brain tells the hub. Best effort, never raises.

Counts only: how many notes a batch created, updated and deleted (POST /v1/brain/changes, docs/runbooks/brain-hub.md). No titles,
paths, drive ids or user names ever go with them. Disabled unless BRAIN_HUB_URL and a token file are configured; the counts are
sent only with BRAIN_REPORT_CHANGES=1 (off by default: they make the librarian use the plan by itself).
"""

from __future__ import annotations

import logging
from pathlib import Path

import httpx

from brain.auth import AuthError, read_secret_file

log = logging.getLogger("brain.events")
MAX_COUNT = 100_000  # the hub takes no more in one request
OPS = "%23ops"  # '#ops', URL-encoded


class HubEvents:
    def __init__(
        self,
        hub_url: str,
        token_file: str,
        client: httpx.AsyncClient | None = None,
        *,
        changes: bool = True,
    ) -> None:
        self.changes = changes
        self._owed = {"created": 0, "updated": 0, "deleted": 0}  # not yet taken by the hub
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
        """Counts the hub does not take are kept and sent with the next batch: a second count costs one review pass more, a
        lost one is a pass that never comes."""
        if not self.changes:
            return
        for key, n in (("created", created), ("updated", updated), ("deleted", deleted)):
            self._owed[key] = min(self._owed[key] + n, MAX_COUNT)
        if not any(self._owed.values()):
            return
        try:
            r = await self._client.post(
                f"{self.url}/v1/brain/changes",
                headers={"Authorization": f"Bearer {read_secret_file(self.token_file)}"},
                json=dict(self._owed),
            )
        except AuthError as e:
            log.warning("hub token file unusable: %s", e)
            return
        except Exception:  # never blocks or fails indexing
            log.warning("hub change count failed", exc_info=False)
            return
        if r.status_code >= 400:
            log.warning("hub change count refused: %s", r.status_code)
            return
        self._owed = dict.fromkeys(self._owed, 0)

    async def alert(self, text: str) -> None:
        """An `#ops` alert (see brain/alerts.py): generic text only."""
        await self._post(OPS, text)

    async def notice(self, kind: str, numbers: dict[str, float], ids: list[str]) -> bool:
        """TASK-239: ask the hub to tell Ayman (fixed words there; numbers and ids from here). False = not delivered."""
        try:
            r = await self._client.post(
                f"{self.url}/v1/brain/notices",
                headers={"Authorization": f"Bearer {read_secret_file(self.token_file)}"},
                json={"kind": kind, "ids": ids, **numbers},
            )
        except Exception:  # includes an unusable token file
            log.warning("hub notice failed", exc_info=False)
            return False
        if r.status_code >= 400:
            log.warning("hub notice refused: %s", r.status_code)
        return r.status_code < 400

    async def close(self) -> None:
        await self._client.aclose()
