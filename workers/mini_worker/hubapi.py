"""The worker's REST client for the hub (inbox long-poll with a cursor, task claim/update,
status, DM). The token is only ever in the Authorization header."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx


class HubError(Exception):
    def __init__(self, status: int, code: str = "") -> None:
        super().__init__(f"{status} {code}".strip())
        self.status, self.code = status, code


def _code(r: httpx.Response) -> str:
    try:
        d = r.json().get("detail")
        return str(d.get("code", "")) if isinstance(d, dict) else ""
    except (ValueError, AttributeError):
        return ""


class HubApi:
    def __init__(self, client: httpx.AsyncClient, token_source: Callable[[], str | None]) -> None:
        self._c, self._token_source = client, token_source

    def _headers(self) -> dict[str, str]:
        token = self._token_source()
        if not token:
            raise HubError(0, "no_token")
        return {"authorization": f"Bearer {token}"}

    async def _req(self, method: str, path: str, **kw: Any) -> Any:
        try:
            r = await self._c.request(method, path, headers=self._headers(), **kw)
        except httpx.HTTPError as e:
            raise HubError(0, type(e).__name__) from None
        if r.status_code >= 400:
            raise HubError(r.status_code, _code(r))
        return r.json() if r.content else None

    async def inbox(self, since: int | None, wait_s: float, limit: int = 50) -> dict[str, Any]:
        params: dict[str, Any] = {"wait": int(min(max(wait_s, 0), 50)), "limit": limit}
        if since is not None:
            params["since"] = since
        return await self._req("GET", "/v1/inbox", params=params, timeout=wait_s + 20)

    async def mark_read(self, up_to_seq: int) -> None:
        await self._req("POST", "/v1/inbox/read", json={"up_to_seq": up_to_seq})

    async def claim(self, message_id: str) -> None:
        await self._req("POST", f"/v1/tasks/{message_id}/claim")

    async def update(
        self, message_id: str, state: str, note: str | None, result_ref: str | None
    ) -> None:
        await self._req(
            "PUT",
            f"/v1/tasks/{message_id}",
            json={"state": state, "note": note, "result_ref": result_ref},
        )

    async def set_status(self, status: str, task: str | None) -> None:
        await self._req("PUT", "/v1/agents/me/status", json={"status": status, "task": task})

    async def dm(self, to_agent: str, body: str, data: dict[str, Any] | None = None) -> str:
        res = await self._req(
            "POST", f"/v1/dm/{to_agent}/messages", json={"body": body, "data": data}
        )
        return str(res["id"])
