"""The PUBLIC ASGI app: the only thing Tailscale Funnel forwards (ADR 0010) (docs/30 §3-4, docs/50 §7).

It serves exactly four paths and 404s everything else (no dashboard, no admin, no REST /v1, no
/internal, no /healthz):
  POST /mcp                   hub tools, the REDUCED set (public/external tiers), same implementations
  POST /brain/mcp             brain-mcp reached through a narrow proxy (its own per-token access rules
                              still apply: public tokens hold no `read_content`)
  GET  /.well-known/oauth-protected-resource[/mcp|/brain/mcp]   RFC 9728 metadata
  POST /a/<slug>/mcp, /a/<slug>/brain/mcp   (TASK-139) one address per owner-created cloud-agent slot; its PRM under
                              /.well-known/oauth-protected-resource/a/<slug>/...; unknown slug = 404

Authorization follows the MCP authorization specification 2026-07-28
(https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization): the server is an
OAuth 2.1 resource server; it publishes Protected Resource Metadata (RFC 9728) and answers a missing
or bad token with 401 and `WWW-Authenticate: Bearer resource_metadata="...", scope="..."`; tokens come
ONLY in the Authorization header (never the query string) and must be issued for THIS resource
(audience check, RFC 8707). Beyond the spec: only public/external tier identities are accepted here
(owner/local tokens belong on the tailnet endpoint), requests are rate limited per agent, bodies are
size capped, and the Host header must be the public host or loopback.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import MutableMapping
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from hub.auth.deps import AuthContext, _deny, authenticate_token
from hub.auth.limiter import is_proxied
from hub.auth.secretfile import SecretFileError, read_secret_file
from hub.config import Settings
from hub.dashboard.router import pin_page
from hub.limits.ratelimit import RateLimiter
from hub.mcp import refused
from hub.mcp.hub import McpHub
from hub.oauth import slots

log = logging.getLogger("hub.public")

PUBLIC_TIERS = ("public", "external")
SCOPES_SUPPORTED = ["hub:read", "hub:send", "hub:tasks", "brain:read"]
PRM_PATH = "/.well-known/oauth-protected-resource"
PROXY_REQUEST_HEADERS = ("content-type", "accept", "mcp-protocol-version", "mcp-session-id")
PROXY_RESPONSE_HEADERS = ("content-type", "mcp-session-id", "cache-control")


class PublicConfigError(ValueError):
    pass


def public_origin(settings: Settings) -> str:
    u = urlsplit(settings.public_base_url)
    if u.scheme != "https" or not u.hostname or u.path not in ("", "/") or u.query or u.fragment:
        raise PublicConfigError("HUB_PUBLIC_BASE_URL must be a plain https origin")
    return f"https://{u.netloc}"


class _TooLarge(Exception):
    pass


class PublicGate:
    """Shared request checks: host, size, rate limit, bearer auth, tier, audience."""

    def __init__(self, hub_app: FastAPI, settings: Settings) -> None:
        self.hub_app, self.s = hub_app, settings
        self.origin = public_origin(settings)
        self.host = urlsplit(self.origin).netloc.lower()
        self.hosts = {self.host, self.host.split(":")[0]}
        self.limiter = RateLimiter(settings.public_rate_per_min, 60.0)
        self._brain_key: str | None = None

    # ---- helpers ---------------------------------------------------------------------------
    def resource(self, path: str) -> str:
        return self.origin + path

    def metadata_url(self, path: str) -> str:
        return f"{self.origin}{PRM_PATH}{path}"

    def challenge(self, path: str, error: str | None = None) -> str:
        scope = (
            "brain:read" if path.endswith("/brain/mcp") else "hub:read"
        )  # least privilege per resource
        parts = [f'resource_metadata="{self.metadata_url(path)}"', f'scope="{scope}"']
        if error:
            parts.insert(0, f'error="{error}"')
        return "Bearer " + ", ".join(parts)

    def host_ok(self, scope: MutableMapping[str, Any]) -> bool:
        """The public host always; loopback host names only for a loopback peer that is NOT behind
        the tunnel (no proxy header at all, see hub.auth.limiter.PROXY_HEADERS): local tests. Traffic
        that came through Tailscale Funnel (or any proxy) must carry the public host."""
        headers = dict(scope.get("headers") or [])
        raw = headers.get(b"host", b"").decode("latin-1").lower()
        host = raw[: raw.index("]") + 1] if raw.startswith("[") else raw.split(":")[0]
        if raw in self.hosts or host in self.hosts:
            return True
        peer = (scope.get("client") or ("", 0))[0]
        proxied = is_proxied(headers.keys())
        return (
            self.s.public_allow_loopback  # off in production: nothing local calls the public app
            and host in ("127.0.0.1", "localhost", "[::1]")
            and peer in ("127.0.0.1", "::1")
            and not proxied
        )

    async def slot_route(self, scope: MutableMapping[str, Any], brain: bool) -> str | None:
        """TASK-139: the resource path of a `/a/<slug>/...` request, or None when the slug is not an owner-created slot (404)."""
        slug = (scope.get("path_params") or {}).get("slug", "")
        if await slots.get(self.hub_app.state.db, slug) is None:
            return None
        return slots.slot_path(slug, brain)

    async def authenticate(
        self, scope: dict[str, Any], path: str, slotted: bool = False
    ) -> AuthContext | Response:
        """AuthContext, or the 401/403/429 response to send. A slot address accepts ONLY tokens issued for that very slot
        resource (no static tokens, no /mcp or other-slot tokens)."""
        request = Request(scope)
        db = self.hub_app.state.db
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            return JSONResponse(
                {"error": "unauthorized"}, 401, headers={"WWW-Authenticate": self.challenge(path)}
            )
        resource = self.resource(path)
        try:
            ctx = await authenticate_token(
                request, db, token, audiences=(resource,) if slotted else (None, resource)
            )
        except HTTPException as e:
            if e.status_code == 429:
                return JSONResponse({"error": "rate_limited"}, 429, headers=e.headers)
            return JSONResponse(
                {"error": "invalid_token"},
                401,
                headers={"WWW-Authenticate": self.challenge(path, "invalid_token")},
            )
        if ctx.tier not in PUBLIC_TIERS:
            # owner/local tokens belong on the tailnet endpoint; treated exactly like a bad token
            await _deny(db, request, "tier_not_public", ctx.agent_id, token=token)
            return JSONResponse(
                {"error": "invalid_token"},
                401,
                headers={"WWW-Authenticate": self.challenge(path, "invalid_token")},
            )
        wait = self.limiter.try_acquire(ctx.agent_id)
        if wait > 0:
            return JSONResponse(
                {"error": "rate_limited"}, 429, headers={"Retry-After": str(int(wait) + 1)}
            )
        return ctx

    def brain_proxy_key(self) -> str | None:
        """The brain service token (the same secret the hub uses to clear brain-mcp's cache)."""
        if self._brain_key is None and self.s.brain_service_token_file:
            try:
                self._brain_key = read_secret_file(self.s.brain_service_token_file)
            except SecretFileError:
                self._brain_key = (
                    None  # loose/foreign/symlinked/missing: the proxy then vouches for nothing
                )
        return self._brain_key

    def declared_too_large(self, scope: MutableMapping[str, Any]) -> bool:
        raw = dict(scope.get("headers") or []).get(b"content-length", b"")
        return raw.isdigit() and int(raw) > self.s.public_max_body_bytes

    def limited_receive(self, receive: Any) -> Any:
        total = 0
        cap = self.s.public_max_body_bytes

        async def wrapped() -> Any:
            nonlocal total
            msg = await receive()
            if msg["type"] == "http.request":
                total += len(msg.get("body", b""))
                if total > cap:
                    raise _TooLarge
            return msg

        return wrapped


_TRACE_KINDS = frozenset(
    k.strip() for k in os.environ.get("HUB_MCP_TRACE_KINDS", "").split(",") if k.strip()
)  # debugging aid, off by default: e.g. HUB_MCP_TRACE_KINDS=gemini logs each /mcp exchange of those kinds
_trace_log = logging.getLogger("hub.public.mcp_trace")


def _no_key(value: Any) -> Any:
    """A (retired) chat key passed as a tool argument is still a credential: never in a log."""
    if isinstance(value, dict):
        return {k: "[redacted]" if k == "agent_key" else _no_key(v) for k, v in value.items()}
    return [_no_key(v) for v in value] if isinstance(value, list) else value


def _trace(scope: Any, ctx: AuthContext, receive: Any, send: Any) -> tuple[Any, Any]:
    """Wrap receive/send to log one line per request: JSON-RPC methods, MCP headers, status, size, and the start of the
    response body. Never the Authorization header or a token."""
    headers = {
        k.decode().lower(): v.decode(errors="replace") for k, v in scope.get("headers") or []
    }
    req, resp, status = bytearray(), bytearray(), [0]

    async def rx() -> Any:
        msg = await receive()
        if msg["type"] == "http.request" and len(req) < 65536:
            req.extend(msg.get("body", b""))
        return msg

    async def tx(msg: Any) -> None:
        if msg["type"] == "http.response.start":
            status[0] = msg["status"]
        elif msg["type"] == "http.response.body":
            resp.extend(msg.get("body", b""))
            if not msg.get("more_body"):
                try:
                    body = json.loads(req) if req else None
                except ValueError:
                    body = None
                items = body if isinstance(body, list) else [body] if body else []
                _trace_log.info(
                    "mcp trace",
                    extra={
                        "agent": ctx.agent_id,
                        "http_method": scope.get("method"),
                        "rpc": [
                            {k: _no_key(i.get(k)) for k in ("method", "id", "params") if k in i}
                            for i in items
                            if isinstance(i, dict)
                        ],
                        "accept": headers.get("accept"),
                        "content_type": headers.get("content-type"),
                        "protocol_version": headers.get("mcp-protocol-version"),
                        "session_id": headers.get("mcp-session-id"),
                        "user_agent": headers.get("user-agent"),
                        "status": status[0],
                        "resp_bytes": len(resp),
                        "resp_head": resp[:1500].decode(errors="replace"),
                    },
                )
        await send(msg)

    return rx, tx


class PublicMcpEndpoint:
    """/mcp: the hub's reduced tool set, mounted from the same tool implementations."""

    path = "/mcp"

    def __init__(self, gate: PublicGate, mcp: McpHub, slotted: bool = False) -> None:
        self.gate, self.mcp, self.slotted = gate, mcp, slotted

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        g = self.gate
        if not g.host_ok(scope):
            await JSONResponse({"error": "not_found"}, 404)(scope, receive, send)
            return
        path = self.path
        if self.slotted and (path := await g.slot_route(scope, False) or "") == "":
            await JSONResponse({"error": "not_found"}, 404)(scope, receive, send)
            return
        ctx = await g.authenticate(scope, path, self.slotted)
        if isinstance(ctx, Response):
            await ctx(scope, receive, send)
            return
        scope["hub_auth"] = ctx  # identity comes from the token only
        scope["hub_app"] = g.hub_app
        started = over = False

        async def tracked_send(msg: Any) -> None:
            nonlocal started
            if over:  # the SDK turns the cut-off body into its own 500: the 413 below is the answer
                return
            started = started or msg["type"] == "http.response.start"
            await send(msg)

        cap = g.s.public_max_body_bytes
        if g.declared_too_large(scope):
            await refused.too_large(g.hub_app.state, ctx, cap, receive)
            await JSONResponse({"error": "payload_too_large"}, 413)(scope, receive, send)
            return
        limited, tx = g.limited_receive(receive), tracked_send

        async def rx() -> Any:
            nonlocal over
            try:
                return await limited()
            except _TooLarge:
                over = True
                raise

        if _TRACE_KINDS and ctx.kind in _TRACE_KINDS:
            rx, tx = _trace(scope, ctx, rx, tx)
        try:
            inner = scope
            if self.slotted:  # the MCP app serves /mcp only: the slot is already in ctx (the identity), not in the path
                inner = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
            await self.mcp.public_app(ctx)(inner, rx, tx)  # reduced
        except* _TooLarge:  # chunked bodies without a Content-Length (the SDK wraps in a group)
            pass
        if over:
            await refused.too_large(g.hub_app.state, ctx, cap)
            if not started:
                await JSONResponse({"error": "payload_too_large"}, 413)(scope, receive, send)


class BrainProxyEndpoint:
    """/brain/mcp: forwards the (already validated) request to brain-mcp on loopback."""

    path = "/brain/mcp"

    def __init__(
        self,
        gate: PublicGate,
        upstream: str,
        client: httpx.AsyncClient | None = None,
        slotted: bool = False,
    ):
        self.gate, self.upstream, self._client, self.slotted = gate, upstream, client, slotted

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        g = self.gate
        if not self.upstream or not g.host_ok(scope):
            await JSONResponse({"error": "not_found"}, 404)(scope, receive, send)
            return
        path = self.path
        if self.slotted and (path := await g.slot_route(scope, True) or "") == "":
            await JSONResponse({"error": "not_found"}, 404)(scope, receive, send)
            return
        ctx = await g.authenticate(scope, path, self.slotted)
        if isinstance(ctx, Response):
            await ctx(scope, receive, send)
            return
        if g.declared_too_large(scope):
            await JSONResponse({"error": "payload_too_large"}, 413)(scope, receive, send)
            return
        request = Request(scope, g.limited_receive(receive))
        if request.method != "POST":
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return
        try:
            body = await request.body()
        except _TooLarge:
            await JSONResponse({"error": "payload_too_large"}, 413)(scope, receive, send)
            return
        headers = {k: v for k, v in request.headers.items() if k.lower() in PROXY_REQUEST_HEADERS}
        headers["authorization"] = request.headers["authorization"]
        # Tell brain-mcp which public resource this request is for (audience check at introspection);
        # the key proves the assertion comes from the hub, not from a client of the private listener.
        key = g.brain_proxy_key()
        if key:
            headers["x-hub-resource"] = g.resource(path)
            headers["x-hub-proxy-key"] = key
        client = self._client or httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0))
        try:
            upstream_req = client.build_request(
                "POST", self.upstream, content=body, headers=headers
            )
            resp = await client.send(upstream_req, stream=True)
        except httpx.HTTPError:
            if self._client is None:
                await client.aclose()
            await JSONResponse({"error": "brain_unavailable"}, 502)(scope, receive, send)
            return
        try:
            out = {k: v for k, v in resp.headers.items() if k.lower() in PROXY_RESPONSE_HEADERS}
            if resp.status_code == 401:
                out["WWW-Authenticate"] = g.challenge(path, "invalid_token")
            await send(
                {
                    "type": "http.response.start",
                    "status": resp.status_code,
                    "headers": [(k.lower().encode(), v.encode()) for k, v in out.items()],
                }
            )
            async for chunk in resp.aiter_raw():
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await send({"type": "http.response.body", "body": b""})
        finally:
            await resp.aclose()
            if self._client is None:
                await client.aclose()


class _UntrustedLoopback:
    """Marks every request so `hub.auth.limiter.client_ip` never reports a loopback peer here as a
    trusted local caller (the failed-auth limiter then applies to it like to anyone)."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] in ("http", "websocket"):
            scope["hub_untrusted_loopback"] = True
        await self.app(scope, receive, send)


class ConsolePassthrough:
    """TASK-104: the Agent OS console on the public host. Forwards /os/* (PIN login, manifest, icons) and /dashboard/* (the
    console) to the hub app. A visitor without a console cookie is sent to the PIN page; the owner-token login page never
    appears here; the admin API (/v1/*) is NOT forwarded: it stays token-only."""

    def __init__(self, gate: PublicGate, hub_app: FastAPI) -> None:
        self.gate, self.hub = gate, hub_app

    async def __call__(self, scope: MutableMapping[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        if not self.gate.host_ok(scope):
            await JSONResponse({"error": "not_found"}, 404)(scope, receive, send)
            return
        path = scope["path"]
        headers = dict(scope.get("headers") or [])
        has_cookie = b"hub_session=" in headers.get(b"cookie", b"")
        open_path = path.startswith(("/os", "/dashboard/static/"))
        if path == "/dashboard/login" or (not has_cookie and not open_path):
            to = "/os/login" if path == "/dashboard/login" else pin_page(Request(scope))
            await RedirectResponse(to, 303)(scope, receive, send)
            return

        async def out(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "http.response.start":
                fixed = []
                for k, v in message.get("headers", []):
                    if k.lower() == b"location" and v == b"/dashboard/login":
                        v = b"/os/login"
                    fixed.append((k, v))
                message = {**message, "headers": fixed}
            await send(message)

        await self.hub(dict(scope), receive, out)


def create_public_app(
    hub_app: FastAPI,
    settings: Settings,
    mcp: McpHub,
    brain_client: httpx.AsyncClient | None = None,
    client_fetcher: Any = None,
    oauth_clock: Any = None,
) -> Starlette:
    gate = PublicGate(hub_app, settings)
    servers = settings.public_authorization_servers or (
        [gate.origin] if settings.public_oauth_enabled else []
    )  # the hub's own AS only once it is switched on (TASK-023); until then static tokens

    def prm(
        path: str, resource: str | None = None, slotted: bool = False, brain: bool = False
    ) -> Any:
        async def handler(request: Request) -> Response:
            if not gate.host_ok(request.scope):
                return JSONResponse({"error": "not_found"}, 404)
            where = path
            if slotted:  # TASK-139: only an owner-created slot has metadata
                where = await gate.slot_route(request.scope, brain) or ""
                if not where:
                    return JSONResponse({"error": "not_found"}, 404)
            doc = {
                "resource": resource or gate.resource(where),
                "authorization_servers": servers,
                "scopes_supported": SCOPES_SUPPORTED,
                "bearer_methods_supported": ["header"],
                "resource_name": "Agent Hub (public)",
            }
            return Response(
                json.dumps(doc),
                media_type="application/json",
                headers={"Cache-Control": "public, max-age=300"},
            )

        return handler

    routes = [
        Route("/mcp", endpoint=PublicMcpEndpoint(gate, mcp)),
        Route(
            PRM_PATH, endpoint=prm("", gate.origin), methods=["GET", "HEAD"]
        ),  # the origin itself
        Route(f"{PRM_PATH}/mcp", endpoint=prm("/mcp"), methods=["GET", "HEAD"]),
    ]
    routes += [  # TASK-139: per-agent addresses (the slug must be an owner-created slot, else 404)
        Route("/a/{slug}/mcp", endpoint=PublicMcpEndpoint(gate, mcp, True)),
        Route(
            f"{PRM_PATH}/a/{{slug}}/mcp", endpoint=prm("", slotted=True), methods=["GET", "HEAD"]
        ),
    ]
    if settings.public_brain_url:
        routes += [
            Route(
                "/a/{slug}/brain/mcp",
                endpoint=BrainProxyEndpoint(gate, settings.public_brain_url, brain_client, True),
            ),
            Route(
                f"{PRM_PATH}/a/{{slug}}/brain/mcp",
                endpoint=prm("", slotted=True, brain=True),
                methods=["GET", "HEAD"],
            ),
            Route(
                "/brain/mcp",
                endpoint=BrainProxyEndpoint(gate, settings.public_brain_url, brain_client),
            ),
            Route(f"{PRM_PATH}/brain/mcp", endpoint=prm("/brain/mcp"), methods=["GET", "HEAD"]),
        ]
    if settings.public_oauth_enabled:  # the hub's own authorization server (TASK-023)
        from hub.oauth.server import oauth_routes

        routes += oauth_routes(gate, client_fetcher, *([oauth_clock] if oauth_clock else []))
    if settings.os_public_enabled:  # the Agent OS console behind the PIN (TASK-104)
        passthrough = ConsolePassthrough(gate, hub_app)
        routes += [
            Route(p, endpoint=passthrough, methods=["GET", "POST", "HEAD"])
            for p in ("/os", "/os/{rest:path}", "/dashboard", "/dashboard/{rest:path}")
        ]
    middleware = [] if settings.public_allow_loopback else [Middleware(_UntrustedLoopback)]
    app = Starlette(routes=routes, middleware=middleware)
    app.state = hub_app.state  # the same db, limits and notifier as the private app
    app.state.public_gate = gate
    with contextlib.suppress(AttributeError):
        app.router.redirect_slashes = False  # no /mcp/ -> /mcp redirects
    return app
