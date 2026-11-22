"""Tell brain-mcp to drop its introspection cache when a token or agent is revoked.

brain-mcp caches introspection answers for 60 s (positive) so a revoked token would otherwise keep
working there for up to a minute. After a revoke the hub POSTs to brain-mcp's
`/internal/cache/clear` with the brain SERVICE token. Best effort: a failure is logged (never the
token) and never fails the revoke; the cache TTL is the backstop.
"""

from __future__ import annotations

import logging
import stat
from pathlib import Path

import httpx

log = logging.getLogger("hub.brain_hook")
TIMEOUT_S = 3.0


class BrainCacheClearer:
    def __init__(self, url: str, token_file: str, client: httpx.AsyncClient | None = None) -> None:
        self.url = url.rstrip("/")
        self.token_file = Path(token_file).expanduser() if token_file else None
        self._client = client

    @property
    def enabled(self) -> bool:
        return bool(self.url and self.token_file)

    async def clear(self) -> bool:
        """True if brain-mcp confirmed. Never raises."""
        if not self.enabled:
            return False
        try:
            assert self.token_file is not None
            st = self.token_file.stat()
            if not str(self.token_file).startswith("/run/secrets/") and st.st_mode & (
                stat.S_IRWXG | stat.S_IRWXO
            ):  # Docker secrets are mounted 0444 inside the container: exempt
                log.warning("brain service token file is readable by others; chmod 600: refusing")
                return False
            token = self.token_file.read_text().strip()
            client = self._client or httpx.AsyncClient(timeout=TIMEOUT_S)
            try:
                r = await client.post(
                    f"{self.url}/internal/cache/clear",
                    headers={"Authorization": f"Bearer {token}"},
                )
            finally:
                if self._client is None:
                    await client.aclose()
        except Exception as e:  # unreachable brain-mcp, missing token file, ...
            log.warning("brain cache clear failed: %s", type(e).__name__)
            return False
        if r.status_code != 200:
            log.warning("brain cache clear refused: %s", r.status_code)
            return False
        cleared = (
            r.json().get("cleared")
            if r.headers.get("content-type", "").startswith("application/json")
            else None
        )
        log.info("brain cache cleared", extra={"cleared": cleared})
        return True

    def clear_sync(self) -> bool:
        """For the CLI (no running event loop)."""
        import asyncio

        return asyncio.run(self.clear())


def from_settings(settings: object, client: httpx.AsyncClient | None = None) -> BrainCacheClearer:
    return BrainCacheClearer(
        getattr(settings, "brain_mcp_url", ""),
        getattr(settings, "brain_service_token_file", ""),
        client,
    )
