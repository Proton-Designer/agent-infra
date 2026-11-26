"""brain-mcp ASGI app: Streamable HTTP at /mcp (mcp SDK 2.x, stateless) and GET /healthz.

Per request: Bearer token -> hub introspection -> Access, stamped on the ASGI scope; the tool set
is chosen from the access (base / +read_note / +admin). Binds 127.0.0.1:8710 (see __main__)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from brain.mcp import tools
from brain.mcp.auth import AuthUnavailable, HubAuth
from brain.mcp.reader import BrainReader
from brain.mcp.source import NoteSource, NullReindexer, Reindexer
from brain.usage import UsageLog
from hub.auth.limiter import client_ip, is_proxied
from hub.limits.auth_failures import AuthFailureLimiter
from hub.limits.ratelimit import RateLimiter

log = logging.getLogger("brain.mcp")
INSTRUCTIONS = "Brain graph over Ayman's notes (pointers only). " + tools.NOTE
CALLS_PER_MIN = 120


@dataclass
class BrainState:
    reader: BrainReader
    source: NoteSource
    auth: HubAuth
    reindexer: Reindexer
    limiter: RateLimiter | None
    auth_limiter: AuthFailureLimiter | None = None
    budgets: bool = False
    usage: UsageLog | None = None
    usage_db: str = "data/brain-usage.db"
    search: str = "v1"


def _security(allowed_hosts: Sequence[str]) -> TransportSecuritySettings:
    extra = [h.strip() for h in allowed_hosts if h.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"] + [f"{h}:*" for h in extra] + extra,
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        + [f"https://{h}" for h in extra],
    )


def _build(content: bool, admin: bool) -> MCPServer:
    server = MCPServer("brain-mcp", instructions=INSTRUCTIONS, version="1")
    for name, spec in tools.REGISTRY.items():
        if (spec.needs_content and not content) or (spec.admin and not admin):
            continue
        server.add_tool(
            spec.fn,
            name=name,
            description=spec.description,
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
        )
    return server


class BrainMcp:
    def __init__(self, state: BrainState, allowed_hosts: Sequence[str] = ()) -> None:
        self.state = state
        self._servers = {(c, a): _build(c, a) for c in (False, True) for a in (False, True)}
        kw: dict[str, Any] = dict(
            streamable_http_path="/mcp",
            stateless_http=True,
            transport_security=_security(allowed_hosts),
        )
        self._apps = {k: s.streamable_http_app(**kw) for k, s in self._servers.items()}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        header = Request(scope).headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            await self._deny(scope, receive, send, 401, "missing bearer token")
            return
        token = token.strip()
        # Failed-auth limiter (same rules as the hub: per ip|token key, loopback exempt) BEFORE
        # a garbage token costs a hub introspection call.
        limiter = self.state.auth_limiter
        key = f"{client_ip(Request(scope))}|{hashlib.sha256(token.encode()).hexdigest()[:16]}"
        if limiter is not None:
            wait = limiter.check(key)
            if wait > 0:
                await JSONResponse(
                    {"detail": "too many failed attempts"}, 429, headers={"Retry-After": str(wait)}
                )(scope, receive, send)
                return
        try:
            access = await self.state.auth.verify(token, self._resource(scope))
        except AuthUnavailable:
            await self._deny(scope, receive, send, 503, "authentication service unavailable")
            return
        if access is None:
            if limiter is not None:
                limiter.fail(key)
            await self._deny(scope, receive, send, 401, "invalid token or no brain access")
            return
        scope["brain_access"] = access
        scope["brain_state"] = self.state
        await self._apps[(access.has_content, access.admin)](scope, receive, send)

    def _resource(self, scope: Any) -> str | None:
        """The public resource the hub's proxy says it is serving, trusted ONLY when the request
        also carries the brain service token (tailscaled and cloudflared both connect from loopback,
        so the peer address proves nothing). Anything else is a private-listener request: None."""
        h = Request(scope).headers
        resource, key = h.get("x-hub-resource"), h.get("x-hub-proxy-key", "")
        if resource and self.state.auth.is_service_token(key.strip()):
            return resource
        return None

    @staticmethod
    async def _deny(scope: Any, receive: Any, send: Any, status: int, msg: str) -> None:
        headers = {"WWW-Authenticate": "Bearer"} if status == 401 else {}
        await JSONResponse({"detail": msg}, status, headers=headers)(scope, receive, send)

    @contextlib.asynccontextmanager
    async def run(self) -> AsyncIterator[None]:
        """All session managers in ONE task (anyio task groups must exit where they entered)."""
        ready, stop = asyncio.Event(), asyncio.Event()

        async def runner() -> None:
            async with contextlib.AsyncExitStack() as stack:
                for srv in self._servers.values():
                    await stack.enter_async_context(srv.session_manager.run())
                ready.set()
                await stop.wait()

        task = asyncio.create_task(runner())
        waiter = asyncio.create_task(ready.wait())
        await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if task.done():
            await task
        try:
            yield
        finally:
            stop.set()
            await task


def create_app(
    reader: BrainReader,
    source: NoteSource,
    auth: HubAuth,
    reindexer: Reindexer | None = None,
    allowed_hosts: Sequence[str] = (),
    calls_per_min: int = CALLS_PER_MIN,
    budgets: bool = False,
    usage_log: bool = False,
    usage_db: str = "data/brain-usage.db",
    search: str = "v1",
) -> Starlette:
    state = BrainState(
        reader,
        source,
        auth,
        reindexer or NullReindexer(),
        RateLimiter(calls_per_min, 60),
        AuthFailureLimiter(),
        budgets=budgets,
        usage=UsageLog(usage_db) if usage_log else None,
        usage_db=usage_db,
        search=search,
    )
    mcp = BrainMcp(state, allowed_hosts)

    async def clear_cache(request: Request) -> JSONResponse:
        """POST /internal/cache/clear with the brain SERVICE token (the hub calls this when a
        token is revoked). Everyone else gets 401; the cache is bounded to 60 s regardless."""
        if is_proxied(request.headers.keys()):  # only the hub calls this, directly on loopback
            return JSONResponse({"detail": "not found"}, 404)
        header = request.headers.get("authorization", "")
        _, _, tok = header.partition(" ")
        ip = client_ip(request)
        key = f"{ip}|cache-clear"  # a per-(ip, endpoint) budget, not just the coarse per-ip cap
        wait = state.auth_limiter.check(key) if state.auth_limiter else 0
        if wait > 0:
            return JSONResponse(
                {"detail": "too many failed attempts"}, 429, headers={"Retry-After": str(wait)}
            )
        if not auth.is_service_token(tok.strip()):
            if state.auth_limiter:
                state.auth_limiter.fail(key)
            log.warning("cache clear refused", extra={"ip": ip})  # never the presented token
            return JSONResponse({"detail": "service token required"}, 401)
        return JSONResponse({"cleared": auth.clear()})

    async def healthz(_: Request) -> JSONResponse:
        ok = await reader.ping()
        return JSONResponse({"status": "ok" if ok else "graph_unavailable"}, 200 if ok else 503)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with mcp.run():
            yield

    return Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/internal/cache/clear", clear_cache, methods=["POST"]),
            Route("/mcp", endpoint=mcp),
        ],
        lifespan=lifespan,
    )
