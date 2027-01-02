"""The connection to the hub's /mcp, with the session's own token and reconnect with backoff.

One background task owns the SDK client session (anyio task groups must be entered and exited by
the same task); callers use `list_tools` / `call_tool`, which fail fast with HubUnavailable while
the hub is unreachable instead of hanging a Claude tool call. Message content is never logged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from hub_channel.token import TokenError

log = logging.getLogger("hub_channel.link")

BACKOFF_START_S = 1.0
BACKOFF_CAP_S = 30.0
MAX_UPLOAD = 25 * 1024 * 1024
REFUSED = "hub refused the session token"
REFUSED_START_S = 30.0  # a refused token is asked with again after this, then twice as long ...
REFUSED_CAP_S = 3600.0  # ... up to an hour: a revoked one stays revoked (one session asked 29,627 times in ten days)
CALL_TIMEOUT_S = 75.0  # above the hub's 50 s long-poll cap


def _check_upload_path(path: str) -> Any:
    from pathlib import Path

    p = Path(path).expanduser()
    if not p.is_absolute():
        raise ValueError("path must be absolute")
    if not p.is_file():
        raise ValueError("no such file")
    if not 0 < p.stat().st_size <= MAX_UPLOAD:
        raise ValueError("file must be 1 byte to 25 MB")
    return p


class HubUnavailable(Exception):
    """The hub can't be reached right now (or no token yet): retry shortly."""


TokenSource = Callable[[], str | None]
HttpFactory = Callable[[dict[str, str]], httpx2.AsyncClient]


def _default_http(headers: dict[str, str]) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(CALL_TIMEOUT_S, connect=10.0))


def dump(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


class HubLink:
    def __init__(
        self,
        url: str,
        token_source: TokenSource,
        *,
        http_factory: HttpFactory = _default_http,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.url, self._token_source, self._http_factory, self._sleep = (
            url,
            token_source,
            http_factory,
            sleep,
        )
        self.base_url = url[: -len("/mcp")] if url.endswith("/mcp") else url.rstrip("/")
        self._session: ClientSession | None = None
        self._worked = False  # a call succeeded on this connection: only then is backoff reset
        self._ready = asyncio.Event()
        self._broken = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.token_error: str | None = None
        self._refused = ("", 0.0, 0.0)  # the token the hub refused, until when it rests, how long
        self.connects = 0
        self._again = asyncio.Event()  # set at every connection, for `next_connect`
        self.instructions: str | None = (
            None  # the hub's server instructions, kept from the last connect (TASK-225)
        )

    # --- lifecycle -------------------------------------------------------------------------
    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="hub-link")

    async def close(self) -> None:
        self._stop.set()
        self._broken.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    async def wait_ready(self, max_wait_s: float) -> bool:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(max_wait_s):
                await self._ready.wait()
        return self._ready.is_set()

    async def next_connect(self, after: int, max_wait_s: float) -> None:
        """Returns at a connection later than the `after`th, or after `max_wait_s`."""
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(max_wait_s):
                while self.connects <= after:
                    self._again.clear()
                    await self._again.wait()

    # --- a refused token -------------------------------------------------------------------
    def _rests_for(self, token: str) -> float:
        """Seconds until this token is worth asking with again; 0 for one the hub has not refused (a new one always is)."""
        refused, until, _ = self._refused
        return max(0.0, until - time.monotonic()) if token == refused else 0.0

    def _note(self, token: str, status: int) -> None:
        """401 = the hub does not know the token or has revoked it: it rests, longer each time. Anything else clears that."""
        if status != 401:
            if token == self._refused[0]:
                self._refused = ("", 0.0, 0.0)
        elif not self._rests_for(token):  # else: one of several asked at the same moment
            refused, _, wait = self._refused
            wait = min(wait * 2, REFUSED_CAP_S) if token == refused else REFUSED_START_S
            self._refused = (token, time.monotonic() + wait, wait)
            log.warning("the hub refused this session's token", extra={"retry_s": int(wait)})

    def _answered(self, token: str, status: int) -> None:
        self._note(token, status)
        if status == 401:
            raise HubUnavailable(REFUSED)

    def _token(self) -> str:
        """The session's token for one request; HubUnavailable when there is none to ask with now."""
        try:
            token = self._token_source()
        except TokenError:
            raise HubUnavailable("token file unusable (see the hub_channel log)") from None
        if not token:
            raise HubUnavailable("no session token yet")
        if self._rests_for(token):
            raise HubUnavailable(REFUSED)
        return token

    async def _run(self) -> None:
        delay = BACKOFF_START_S
        while not self._stop.is_set():
            try:
                token = self._token_source()
            except TokenError as e:  # a bad file stays bad until fixed: say so, keep trying slowly
                # the detail (it can name a mode) goes to the local log only; tool results get a
                # generic text with no paths
                self.token_error = "token file unusable (see the hub_channel log)"
                log.error("token unusable", extra={"error": "TokenError", "detail": str(e)})
                await self._sleep(min(delay, BACKOFF_CAP_S))
                delay = min(delay * 2, BACKOFF_CAP_S)
                continue
            self.token_error = None
            if not token:  # the SessionStart hook hasn't written it yet
                await self._sleep(1.0)
                continue
            if rest := self._rests_for(token):
                self.token_error = REFUSED
                await self._sleep(min(rest, BACKOFF_CAP_S))  # a new token may come sooner
                continue

            async def heard(r: httpx2.Response, token: str = token) -> None:
                self._note(token, r.status_code)  # the SDK's own error does not say which it was

            try:
                http = self._http_factory({"authorization": f"Bearer {token}"})
                http.event_hooks["response"].append(heard)
                async with (
                    http,
                    streamable_http_client(self.url, http_client=http) as (r, w),
                    ClientSession(r, w) as session,
                ):
                    hello = await session.initialize()
                    self.instructions = getattr(hello, "instructions", None)
                    self._session = session
                    self.connects += 1
                    self._again.set()
                    self._worked = False
                    self._broken.clear()
                    self._ready.set()
                    await self._broken.wait()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # hub down, token rejected, protocol hiccup
                log.warning("hub connection failed", extra={"error": type(e).__name__})
            finally:
                self._session = None
                self._ready.clear()
            if self._stop.is_set():
                return
            if self._worked:  # the hub really answered something: start the backoff over
                delay = BACKOFF_START_S
            await self._sleep(delay)
            delay = min(delay * 2, BACKOFF_CAP_S)

    # --- calls -----------------------------------------------------------------------------
    async def _session_or_raise(self, wait_s: float) -> ClientSession:
        if self._session is None and not await self.wait_ready(wait_s):
            raise HubUnavailable(self.token_error or "hub unreachable or no session token yet")
        if self._session is None:
            raise HubUnavailable("hub connection dropped")
        return self._session

    async def _guard(self, coro: Awaitable[Any]) -> Any:
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                result = await coro
            self._worked = True
            return result
        except (asyncio.CancelledError, KeyboardInterrupt):
            raise
        except Exception as e:
            self._broken.set()  # reconnect before the next call
            raise HubUnavailable(f"hub call failed: {type(e).__name__}") from None

    async def list_tools(self, wait_s: float = 5.0) -> list[dict[str, Any]]:
        session = await self._session_or_raise(wait_s)
        result = await self._guard(session.list_tools())
        return [dump(t) for t in result.tools]

    async def call_tool(
        self, name: str, arguments: dict[str, Any] | None, wait_s: float = 5.0
    ) -> dict[str, Any]:
        session = await self._session_or_raise(wait_s)
        result = await self._guard(session.call_tool(name, arguments or {}))
        return dump(result)

    async def inbox(
        self, since: int | None, wait_s: float, *, mentions_only: bool = True, limit: int = 20
    ) -> dict[str, Any]:
        """`GET /v1/inbox` (REST) with a seq cursor: a true long-poll that returns only messages
        NEWER than `since` (no mark-read, no audit row, no presence write). Returns the hub's JSON
        ({messages, next_since, retry})."""
        token = self._token()
        params: dict[str, Any] = {
            "wait": int(min(max(wait_s, 0), 50)),
            "mentions_only": "true" if mentions_only else "false",
            "limit": limit,
        }
        if since is not None:
            params["since"] = since
        try:
            async with self._http_factory({"authorization": f"Bearer {token}"}) as http:
                r = await http.get(self.base_url + "/v1/inbox", params=params)
        except Exception as e:
            raise HubUnavailable(f"hub call failed: {type(e).__name__}") from None
        self._answered(token, r.status_code)
        if r.status_code == 403:
            raise HubUnavailable(REFUSED)
        if r.status_code != 200:
            raise HubUnavailable(f"hub answered {r.status_code}")
        self._worked = True
        return r.json()

    async def put_channel(self, body: dict[str, Any]) -> None:
        """`PUT /v1/agents/me/channel` (CHANNEL-PLUGIN): whether this session carries a channel (facts about the command line only)."""
        token = self._token()
        try:
            async with self._http_factory({"authorization": f"Bearer {token}"}) as http:
                r = await http.put(self.base_url + "/v1/agents/me/channel", json=body)
        except Exception as e:
            raise HubUnavailable(f"hub call failed: {type(e).__name__}") from None
        self._answered(token, r.status_code)
        if r.status_code != 200:
            raise HubUnavailable(f"hub answered {r.status_code}")

    async def put_context(self, body: dict[str, Any]) -> None:
        """`PUT /v1/agents/me/context` (TASK-194): this session's own context-window use (numbers only). Raises HubUnavailable."""
        token = self._token()
        try:
            async with self._http_factory({"authorization": f"Bearer {token}"}) as http:
                r = await http.put(self.base_url + "/v1/agents/me/context", json=body)
        except Exception as e:
            raise HubUnavailable(f"hub call failed: {type(e).__name__}") from None
        self._answered(token, r.status_code)
        if r.status_code != 200:
            raise HubUnavailable(f"hub answered {r.status_code}")

    async def reactions(self, since: int | None) -> dict[str, Any]:
        """`GET /v1/reactions` (TASK-142): reactions others added to my messages after `since` (a reaction id; default: after the
        hub's read cursor). Returns {reactions, next_since}. Raises HubUnavailable like `inbox` (an older hub answers 404)."""
        token = self._token()
        params: dict[str, Any] = {"limit": 50}
        if since is not None:
            params["since"] = since
        try:
            async with self._http_factory({"authorization": f"Bearer {token}"}) as http:
                r = await http.get(self.base_url + "/v1/reactions", params=params)
        except Exception as e:
            raise HubUnavailable(f"hub call failed: {type(e).__name__}") from None
        self._answered(token, r.status_code)
        if r.status_code != 200:
            raise HubUnavailable(f"hub answered {r.status_code}")
        return r.json()

    async def pending(self) -> dict[str, Any]:
        """`GET /v1/agents/me/pending` (TASK-210): the directives this agent holds ({directives, text}). Raises HubUnavailable like
        `inbox` (an older hub answers 404)."""
        token = self._token()
        try:
            async with self._http_factory({"authorization": f"Bearer {token}"}) as http:
                r = await http.get(self.base_url + "/v1/agents/me/pending")
        except Exception as e:
            raise HubUnavailable(f"hub call failed: {type(e).__name__}") from None
        self._answered(token, r.status_code)
        if r.status_code != 200:
            raise HubUnavailable(f"hub answered {r.status_code}")
        return r.json()

    async def upload(
        self, path: str, *, room: str | None = None, to_agent: str | None = None
    ) -> dict[str, Any]:
        """TASK-165: upload a LOCAL file (this session's machine) as a message attachment: `POST /v1/rooms/{room}/attachments` or
        `/v1/dm/{agent}/attachments` with this session's token. Returns the hub's {id, name, mime, size, image}; the id goes in
        `attachments` of the next `send`. Raises ValueError for a bad path, HubUnavailable like `inbox`."""
        import mimetypes
        import os
        from urllib.parse import quote

        if (room is None) == (to_agent is None):
            raise ValueError("give exactly one of room or to_agent")
        p = await asyncio.to_thread(_check_upload_path, path)
        token = self._token()
        url = self.base_url + (
            f"/v1/rooms/{quote(room or '', safe='')}/attachments"
            if room is not None
            else f"/v1/dm/{quote(to_agent or '', safe='')}/attachments"
        )
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        try:
            with p.open("rb") as fh:
                async with self._http_factory({"authorization": f"Bearer {token}"}) as http:
                    r = await http.post(url, files={"file": (os.path.basename(p.name), fh, mime)})
        except Exception as e:
            raise HubUnavailable(f"hub call failed: {type(e).__name__}") from None
        self._answered(token, r.status_code)
        if r.status_code != 201:
            try:
                d = r.json().get("detail")
                msg = d if isinstance(d, str) else (d or {}).get("message", "")
            except Exception:
                msg = ""
            raise ValueError(f"hub answered {r.status_code}: {msg}"[:200])
        self._worked = True
        return r.json()
