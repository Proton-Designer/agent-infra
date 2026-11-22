"""Bearer token -> Access via the hub's POST /v1/auth/introspect (one identity registry).

The brain service authenticates to the hub with its OWN token (scope `auth:introspect`); client
tokens are only ever sent to the hub for validation, never to Google (CLAUDE.md). Positive
answers are cached for 60 s, negative ones for 5 s; the cache key is a hash, never the token."""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable

import httpx

from brain.mcp.access import Access, from_introspection

POSITIVE_TTL_S = 60.0
NEGATIVE_TTL_S = 5.0
MAX_CACHE = 2048


class AuthUnavailable(Exception):
    """The hub could not be asked (down, service token rejected): fail closed with a 503."""


class HubAuth:
    def __init__(
        self,
        client: httpx.AsyncClient,
        service_token: str,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client, self._service_token, self._clock = client, service_token, clock
        self._cache: dict[str, tuple[float, Access | None]] = {}

    def is_service_token(self, token: str) -> bool:
        import hmac

        return bool(self._service_token) and hmac.compare_digest(token, self._service_token)

    def clear(self) -> int:
        """Forget every cached introspection answer (called when the hub reports a revocation).
        The next request re-introspects, so a revoked token stops working within one request."""
        n = len(self._cache)
        self._cache.clear()
        return n

    async def verify(self, token: str, resource: str | None = None) -> Access | None:
        """Access for an active token with a brain read scope; None for everything else.

        `resource` is the audience this request is served for (RFC 8707): None on the private
        listener (only audience-less tokens are active), the public brain resource URL when the
        hub's public proxy vouches for it."""
        key = hashlib.sha256(f"{resource}|{token}".encode()).hexdigest()[:32]
        now = self._clock()
        hit = self._cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
        try:
            r = await self._client.post(
                "/v1/auth/introspect",
                json={"token": token, "resource": resource},
                headers={"authorization": f"Bearer {self._service_token}"},
            )
        except httpx.HTTPError as e:
            raise AuthUnavailable("hub unreachable") from e
        if r.status_code in (401, 403, 429) or r.status_code >= 500:
            raise AuthUnavailable(f"hub introspection failed: {r.status_code}")
        data = r.json()
        access = from_introspection(data) if data.get("active") else None
        if len(self._cache) >= MAX_CACHE:
            self._cache = {k: v for k, v in self._cache.items() if v[0] > now}
            if len(self._cache) >= MAX_CACHE:
                self._cache.clear()
        ttl = POSITIVE_TTL_S if access else NEGATIVE_TTL_S
        self._cache[key] = (now + ttl, access)
        return access
