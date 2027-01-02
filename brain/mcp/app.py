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

from brain import company, findings, proposals
from brain.mcp import admin, tools
from brain.mcp.access import Access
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
PING_S = 3.0  # /healthz: the watchdog waits 10 s and the heartbeat 5 s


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
    ppr: bool = False  # W2-17: personalized PageRank in the v2 search (only with search = hybrid)
    index_tokens: int | None = None  # TASK-220: None = the INDEX is off
    state_path: str = "data/indexer.db"  # the indexer's state db, read only (findings)
    eval_report: str = "data/brain-eval/report.json"
    proposals_db: str | None = None  # TASK-246: None = proposals are off


def _security(allowed_hosts: Sequence[str]) -> TransportSecuritySettings:
    extra = [h.strip() for h in allowed_hosts if h.strip()]
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"] + [f"{h}:*" for h in extra] + extra,
        allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"]
        + [f"https://{h}" for h in extra],
    )


def _build(content: bool, admin: bool, index: bool = False, propose: bool = False) -> MCPServer:
    server = MCPServer("brain-mcp", instructions=INSTRUCTIONS, version="1")
    for name, spec in tools.REGISTRY.items():
        if (
            (spec.needs_content and not content)
            or (spec.admin and not admin)
            or (name == tools.INDEX_TOOL and not index)
            or (name in tools.PROPOSAL_TOOLS and not propose)
        ):
            continue
        server.add_tool(
            spec.fn,
            name=name,
            description=spec.description,
            annotations=ToolAnnotations(
                read_only_hint=name != "propose_edit", open_world_hint=False
            ),
        )
    return server


class BrainMcp:
    def __init__(self, state: BrainState, allowed_hosts: Sequence[str] = ()) -> None:
        self.state = state
        index = state.index_tokens is not None
        propose = state.proposals_db is not None
        self._servers = {
            (c, a): _build(c, a, index, propose) for c in (False, True) for a in (False, True)
        }
        kw: dict[str, Any] = dict(
            streamable_http_path="/mcp",
            stateless_http=True,
            transport_security=_security(allowed_hosts),
        )
        self._apps = {k: s.streamable_http_app(**kw) for k, s in self._servers.items()}

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            return
        access = await self._authenticate(scope, receive, send)
        if access is None:
            return
        scope["brain_access"] = access
        scope["brain_state"] = self.state
        await self._apps[(access.has_content, access.admin)](scope, receive, send)

    async def index(self, scope: Any, receive: Any, send: Any) -> None:
        """GET /index[?domain=]: the same INDEX as the brain_index tool, for a SessionStart hook (no MCP client there)."""
        if self.state.index_tokens is None:
            await JSONResponse({"detail": "the Brain INDEX is off"}, 404)(scope, receive, send)
            return
        access = await self._authenticate(scope, receive, send)
        if access is None:
            return
        wait = (
            0.0
            if access.admin or self.state.limiter is None
            else self.state.limiter.try_acquire(access.agent_id)
        )
        if wait > 0:
            response = JSONResponse(
                {"detail": "rate limit exceeded"}, 429, headers={"Retry-After": str(int(wait) + 1)}
            )
        else:
            try:
                built = await tools.build_index(
                    self.state, access, Request(scope).query_params.get("domain")
                )
                response = JSONResponse({"trust": tools.TRUST, "note": tools.NOTE, **built})
                log.info("brain index", extra={"agent_id": access.agent_id})
            except Exception as e:  # class name only: driver messages can carry query text
                log.error("index failed", extra={"error": type(e).__name__})
                response = JSONResponse({"detail": "graph unavailable"}, 503)
        await response(scope, receive, send)

    async def find(self, scope: Any, receive: Any, send: Any) -> None:
        """GET /find?q=: the few notes that bear on a card's title, for the hook that runs when a card starts."""
        access = await self._authenticate(scope, receive, send)
        if access is None:
            return
        wait = (
            0.0
            if access.admin or self.state.limiter is None
            else self.state.limiter.try_acquire(access.agent_id)
        )
        if wait > 0:
            response = JSONResponse(
                {"detail": "rate limit exceeded"}, 429, headers={"Retry-After": str(int(wait) + 1)}
            )
        else:
            try:
                asked = Request(scope).query_params
                found = await tools.find_notes(
                    self.state, access, asked.get("q", ""), asked.get("team", "")
                )
                if self.state.usage:
                    self.state.usage.record(access.agent_id, "find_notes", {}, found)
                response = JSONResponse({"trust": tools.TRUST, "note": tools.NOTE, "found": found})
            except Exception as e:  # class name only: driver messages can carry query text
                log.error("find failed", extra={"error": type(e).__name__})
                response = JSONResponse({"detail": "graph unavailable"}, 503)
        await response(scope, receive, send)

    async def _authenticate(self, scope: Any, receive: Any, send: Any) -> Access | None:
        """The caller's access, or None after the refusal has been sent."""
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
        return access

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


class _Index:
    """An ASGI object (a function would be given a Request): GET /index."""

    def __init__(self, mcp: BrainMcp) -> None:
        self.mcp = mcp

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.mcp.index(scope, receive, send)


class _Find:
    """GET /find."""

    def __init__(self, mcp: BrainMcp) -> None:
        self.mcp = mcp

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        await self.mcp.find(scope, receive, send)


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
    ppr: bool = False,
    index_tokens: int | None = None,
    state_path: str = "data/indexer.db",
    admin_views: bool = False,
    eval_report: str = "data/brain-eval/report.json",
    proposals_db: str | None = None,
    company_answers: str | None = None,  # item 30: None = the company link is off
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
        ppr=ppr,
        index_tokens=index_tokens,
        state_path=state_path,
        eval_report=eval_report,
        proposals_db=proposals_db,
    )
    mcp = BrainMcp(state, allowed_hosts)

    def refuse(request: Request, what: str) -> JSONResponse | None:
        """The service token, directly on loopback: the hub and nobody else. None = go on."""
        if is_proxied(request.headers.keys()):
            return JSONResponse({"detail": "not found"}, 404)
        header = request.headers.get("authorization", "")
        _, _, tok = header.partition(" ")
        ip = client_ip(request)
        key = f"{ip}|{what}"  # a per-(ip, endpoint) budget, not just the coarse per-ip cap
        wait = state.auth_limiter.check(key) if state.auth_limiter else 0
        if wait > 0:
            return JSONResponse(
                {"detail": "too many failed attempts"}, 429, headers={"Retry-After": str(wait)}
            )
        if not auth.is_service_token(tok.strip()):
            if state.auth_limiter:
                state.auth_limiter.fail(key)
            # never the presented token
            log.warning("%s refused", what.replace("-", " "), extra={"ip": ip})
            return JSONResponse({"detail": "service token required"}, 401)
        return None

    async def clear_cache(request: Request) -> JSONResponse:
        """POST /internal/cache/clear with the brain SERVICE token (the hub calls this when a
        token is revoked). Everyone else gets 401; the cache is bounded to 60 s regardless."""
        return refuse(request, "cache-clear") or JSONResponse({"cleared": auth.clear()})

    async def admin_view(request: Request) -> JSONResponse:
        """TASK-236: GET /admin/health, GET /admin/findings?state&kind, POST /admin/findings/{id}/dismiss."""
        if refused := refuse(request, "admin-view"):
            return refused
        try:
            if request.method == "POST":
                done = await asyncio.to_thread(
                    findings.dismiss, state.state_path, request.path_params["finding"]
                )
                log.info("finding dismissed", extra={"ok": done})
                return JSONResponse({"dismissed": done}, 200 if done else 404)
            if request.url.path.endswith("/findings"):
                q = request.query_params
                return JSONResponse(
                    await admin.finding_list(
                        state.reader, state.state_path, q.get("kind"), q.get("state") or "open"
                    )
                )
            return JSONResponse(await admin.health(state))
        except Exception as e:  # class name only: driver messages can carry query text
            log.error("admin view failed", extra={"error": type(e).__name__})
            return JSONResponse({"detail": "graph unavailable"}, 503)

    async def proposal_view(request: Request) -> JSONResponse:
        """TASK-246: GET /admin/proposals, POST /admin/proposals/{id}/accept|reject (the console, for Ayman)."""
        if refused := refuse(request, "admin-view"):
            return refused
        db = state.proposals_db
        assert db is not None  # the routes exist only with proposals on
        try:
            if request.method == "POST":
                pid, verb = request.path_params["proposal"], request.path_params["verb"]
                if verb == "accept":
                    done = await asyncio.to_thread(proposals.accept, db, pid)
                elif verb == "reject":
                    done = await asyncio.to_thread(
                        proposals.reject, db, pid, proposals.OWNER, "rejected by Ayman"
                    )
                else:
                    return JSONResponse({"detail": "not found"}, 404)
                log.info("proposal decided by the owner", extra={"verb": verb, "ok": done})
                return JSONResponse({"done": done}, 200 if done else 404)
            return JSONResponse(await admin.proposal_list(state.reader, db))
        except Exception as e:  # class name only
            log.error("proposal view failed", extra={"error": type(e).__name__})
            return JSONResponse({"detail": "unavailable"}, 503)

    async def company_view(request: Request) -> JSONResponse:
        """Item 30: GET /admin/company, POST /admin/company/{note}/offer|keep (the Brain page, for Ayman). Titles only."""
        if refused := refuse(request, "admin-view"):
            return refused
        assert company_answers is not None  # the routes exist only with the link on
        try:
            notes = await state.reader.business_notes(admin.owner_access())
            if request.method == "POST":
                wanted, answer = request.path_params["note"], request.path_params["answer"]
                note = next((n for n in notes if str(n.get("drive_id")) == wanted), None)
                if note is None:
                    return JSONResponse({"detail": "not found"}, 404)
                try:
                    await asyncio.to_thread(company.decide, company_answers, note, answer)
                except ValueError:
                    return JSONResponse({"done": False}, 409)
                log.info("company note answered by the owner", extra={"answer": answer})
                return JSONResponse({"done": True})
            answers = await asyncio.to_thread(company.load_answers, company_answers)
            return JSONResponse(company.page(notes, answers))
        except Exception as e:  # class name only
            log.error("company view failed", extra={"error": type(e).__name__})
            return JSONResponse({"detail": "unavailable"}, 503)

    pinging: asyncio.Task[bool] | None = None

    async def healthz(_: Request) -> JSONResponse:
        """Answers within PING_S whatever Neo4j does: the watchdog takes silence for a hung brain-mcp and restarts it, and
        the driver retries for 30 s when Neo4j is gone. A ping that is still out is waited for again, never joined by another
        (waiting, not cancelling: a driver that does not let go must not hold the answer)."""
        nonlocal pinging
        if pinging is None or pinging.done():
            pinging = asyncio.create_task(reader.ping())
        done, _pending = await asyncio.wait({pinging}, timeout=PING_S)
        if done and pinging.exception() is None and pinging.result():
            return JSONResponse({"status": "ok"}, 200)
        return JSONResponse({"status": "graph_unavailable", "cause": "neo4j"}, 503)

    @contextlib.asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with mcp.run():
            yield

    views = [
        Route("/admin/health", admin_view, methods=["GET"]),
        Route("/admin/findings", admin_view, methods=["GET"]),
        Route("/admin/findings/{finding}/dismiss", admin_view, methods=["POST"]),
    ]
    proposal_views = [
        Route("/admin/proposals", proposal_view, methods=["GET"]),
        Route("/admin/proposals/{proposal}/{verb}", proposal_view, methods=["POST"]),
    ]
    company_views = [
        Route("/admin/company", company_view, methods=["GET"]),
        Route("/admin/company/{note}/{answer}", company_view, methods=["POST"]),
    ]
    return Starlette(
        routes=[
            Route("/healthz", healthz),
            Route("/internal/cache/clear", clear_cache, methods=["POST"]),
            Route("/mcp", endpoint=mcp),
            Route("/index", endpoint=_Index(mcp), methods=["GET"]),
            Route("/find", endpoint=_Find(mcp), methods=["GET"]),
            *(views if admin_views else []),
            *(proposal_views if admin_views and proposals_db else []),
            *(company_views if admin_views and company_answers else []),
        ],
        lifespan=lifespan,
    )
