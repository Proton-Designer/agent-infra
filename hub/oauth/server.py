"""The authorization server's HTTP endpoints, mounted on the PUBLIC app only when
HUB_PUBLIC_OAUTH_ENABLED. OAuth 2.1: authorization code + PKCE S256, public clients identified by a
Client ID Metadata Document URL (MCP authorization spec 2026-07-28), `resource` indicators (RFC 8707),
`iss` in authorization responses (RFC 9207), refresh rotation, RFC 7009 revocation. No tokens ever in
query strings except the authorization `code` the protocol itself puts in the redirect.

Consent is out of band: the owner approves from the PRIVATE dashboard (the owner's credentials are
never typed on the public host). The waiting browser page polls until that happens."""

from __future__ import annotations

import html
import secrets
import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from hub.auth.limiter import client_ip
from hub.limits.ratelimit import RateLimiter
from hub.oauth import service
from hub.oauth.cimd import ClientMetadataError, fetch_client_metadata
from hub.public.app import SCOPES_SUPPORTED, PublicGate

MAX_FORM_BYTES = 8192
POLL_SECONDS = 2
Fetcher = Callable[[str], Awaitable[dict[str, Any]]]
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def with_params(uri: str, **params: str | None) -> str:
    u = urlsplit(uri)
    q = parse_qsl(u.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v]
    return urlunsplit((u.scheme, u.netloc, u.path, urlencode(q), ""))


def page(title: str, body: str, nonce: str | None = None, status: int = 200) -> HTMLResponse:
    csp = "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    if nonce:
        csp += f"; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; connect-src 'self'"
    else:
        csp += "; style-src 'unsafe-inline'"
    doc = (
        "<!doctype html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title>"
        "<style"
        + (f" nonce={nonce}" if nonce else "")
        + ">body{font:16px system-ui;max-width:34em;margin:3em auto;padding:0 1em}"
        "code{font-size:1.4em;letter-spacing:.1em}</style>"
        f"<body>{body}</body></html>"
    )
    return HTMLResponse(doc, status, headers={"Content-Security-Policy": csp, "Referrer-Policy": "no-referrer",
                                              "X-Frame-Options": "DENY", **NO_STORE})  # fmt: skip


def oauth_routes(
    gate: PublicGate, fetch: Fetcher | None = None, clock: Callable[[], float] = time.monotonic
) -> list[Route]:
    origin = gate.origin

    class _LazyDb:  # the hub's database opens in its lifespan, after this app is constructed
        def __getattr__(self, name: str) -> Any:
            return getattr(gate.hub_app.state.db, name)

    db: Any = _LazyDb()
    # Separate budgets: the waiting page polls every 2 s for up to 10 minutes, so polls are limited
    # per REQUEST ID (not per IP) and must never eat the budget of authorize/token/revoke.
    do_fetch: Fetcher = fetch or fetch_client_metadata
    limits = {
        "authorize": RateLimiter(10, 60.0, clock),
        "poll_ip": RateLimiter(240, 60.0, clock),  # a few tabs / a shared NAT
        "poll_id": RateLimiter(40, 60.0, clock),  # 1 per 1.5 s per request
        "token": RateLimiter(30, 60.0, clock),
        "revoke": RateLimiter(30, 60.0, clock),
    }

    def limited(request: Request, *keys: tuple[str, str]) -> Response | None:
        if not gate.host_ok(request.scope):
            return JSONResponse({"error": "not_found"}, 404)
        for name, key in keys:
            wait = limits[name].try_acquire(key)
            if wait > 0:
                return JSONResponse(
                    {"error": "slow_down", "status": "slow_down"},
                    429,
                    headers={"Retry-After": str(int(wait) + 1)},
                )
        return None

    def err(status: int, error: str, desc: str = "") -> JSONResponse:
        body = {"error": error, **({"error_description": desc} if desc else {})}
        return JSONResponse(body, status, headers=NO_STORE)

    async def metadata(request: Request) -> Response:
        if not gate.host_ok(request.scope):
            return JSONResponse({"error": "not_found"}, 404)
        doc = {
            "issuer": origin,
            "authorization_endpoint": f"{origin}/oauth/authorize",
            "token_endpoint": f"{origin}/oauth/token",
            "revocation_endpoint": f"{origin}/oauth/revoke",
            "scopes_supported": SCOPES_SUPPORTED,
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
        }
        return JSONResponse(doc, headers={"Cache-Control": "public, max-age=300"})

    async def authorize(request: Request) -> Response:
        if (blocked := limited(request, ("authorize", client_ip(request)))) is not None:
            return blocked
        q = request.query_params
        client_id = q.get("client_id", "")
        redirect_uri = q.get("redirect_uri", "")
        try:  # 1. who is asking? Errors here are shown, never redirected (the URI is untrusted yet)
            client = await service.cached_client(db, client_id)
            if client is None:
                client = await do_fetch(client_id)
                await service.store_client(db, client)
        except ClientMetadataError as e:
            return page(
                "Cannot authorize",
                f"<h1>Cannot authorize</h1><p>{html.escape(str(e))}</p>",
                status=400,
            )
        if redirect_uri not in client["redirect_uris"]:
            return page("Cannot authorize", "<h1>Cannot authorize</h1><p>redirect_uri is not registered by this client.</p>", status=400)  # fmt: skip
        state = q.get("state")

        def back(error: str, desc: str) -> Response:
            return Response(status_code=302, headers={**NO_STORE, "Location": with_params(
                redirect_uri, error=error, error_description=desc, state=state, iss=origin)})  # fmt: skip

        if q.get("response_type") != "code":
            return back("unsupported_response_type", "only response_type=code")
        if q.get("code_challenge_method") != "S256":
            return back("invalid_request", "PKCE with code_challenge_method=S256 is required")
        try:
            resource = service.normalize_resource(origin, q.get("resource"))
            rid, secret = await service.create_request(
                db, client=client, redirect_uri=redirect_uri, state=state, scope=q.get("scope", ""),
                resource=resource, code_challenge=q.get("code_challenge", ""), ip=client_ip(request),
            )  # fmt: skip
        except service.OAuthError as e:
            return back(e.error, e.description)
        nonce = secrets.token_urlsafe(16)
        body = (
            f"<h1>Connect {html.escape(client_id.split('/')[2])}</h1>"
            f"<p>Client name (self-declared): {html.escape(client['client_name'])}. This needs the owner's approval "
            "in the private hub dashboard (Connections).</p>"
            f"<p>Approval code: <code>{html.escape(rid[-6:])}</code></p>"
            "<p>Only approve if this code is the one the dashboard shows for you.</p>"
            f'<p id=s>Waiting for approval…</p><div id=d data-id="{html.escape(rid)}" '
            f'data-secret="{html.escape(secret)}" data-every="{POLL_SECONDS}"></div>'
            f"<script nonce={nonce}>"
            "const d=document.getElementById('d').dataset,s=document.getElementById('s');let n=Number(d.every);"
            "async function t(){let again=true;try{const r=await fetch('/oauth/poll',{method:'POST',headers:{"
            "'content-type':'application/json'},body:JSON.stringify({id:d.id,secret:d.secret})});"
            "if(r.status===429){n=Math.min(n*2,30)}else if(r.ok){n=Number(d.every);const j=await r.json();"
            "if(j.redirect){location.replace(j.redirect);return}"
            "if(j.status==='expired'||j.status==='unknown'||j.status==='redeemed'||j.status==='issued')"
            "{s.textContent='This request is no longer valid.';again=false}}"
            "}catch(e){n=Math.min(n*2,30)}if(again)setTimeout(t,n*1000)}t()</script>"
        )
        return page("Connect", body, nonce)

    async def poll(request: Request) -> Response:
        if not gate.host_ok(request.scope):
            return JSONResponse({"error": "not_found"}, 404)
        raw = await request.body()
        if len(raw) > 1024:
            return err(413, "invalid_request")
        try:
            data = await request.json()
            rid, secret = str(data["id"]), str(data["secret"])
        except (ValueError, KeyError, TypeError):
            return err(400, "invalid_request")
        if (
            blocked := limited(request, ("poll_ip", client_ip(request)), ("poll_id", rid[:40]))
        ) is not None:
            return blocked
        res = await service.poll(db, rid, secret)
        row = res.get("row") or {}
        out: dict[str, Any] = {"status": res["status"]}
        if res["status"] == "approved" and res.get("code"):
            out["redirect"] = with_params(
                row["redirect_uri"], code=res["code"], state=row["state"], iss=origin
            )
        elif res["status"] == "denied":
            out["redirect"] = with_params(
                row["redirect_uri"], error="access_denied", state=row["state"], iss=origin
            )
        return JSONResponse(out, headers=NO_STORE)

    async def form(request: Request) -> dict[str, str] | None:
        if int(request.headers.get("content-length", "0") or 0) > MAX_FORM_BYTES:
            return None
        if "application/x-www-form-urlencoded" not in request.headers.get("content-type", ""):
            return None
        body = (await request.body())[: MAX_FORM_BYTES + 1]
        if len(body) > MAX_FORM_BYTES:
            return None
        return dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))

    async def token(request: Request) -> Response:
        if (blocked := limited(request, ("token", client_ip(request)))) is not None:
            return blocked
        f = await form(request)  # parameters come ONLY from the POST body, never the query string
        if f is None:
            return err(400, "invalid_request", "send application/x-www-form-urlencoded")
        grant = f.get("grant_type")
        try:
            if grant == "authorization_code":
                out = await service.redeem_code(
                    db, code=f.get("code", ""), client_id=f.get("client_id", ""),
                    redirect_uri=f.get("redirect_uri", ""), verifier=f.get("code_verifier", ""),
                    resource=f.get("resource"), origin=origin,
                )  # fmt: skip
            elif grant == "refresh_token":
                out = await service.refresh(
                    db, token=f.get("refresh_token", ""), client_id=f.get("client_id", ""),
                    resource=f.get("resource"), origin=origin,
                )  # fmt: skip
            else:
                return err(400, "unsupported_grant_type")
        except service.OAuthError as e:
            return err(400, e.error, e.description)
        return JSONResponse(out, headers=NO_STORE)

    async def revoke(request: Request) -> Response:
        if (blocked := limited(request, ("revoke", client_ip(request)))) is not None:
            return blocked
        f = await form(request)
        if f is None or not f.get("token"):
            return err(400, "invalid_request")
        await service.revoke_token(db, f["token"])
        return JSONResponse({}, headers=NO_STORE)

    return [
        Route("/.well-known/oauth-authorization-server", metadata, methods=["GET", "HEAD"]),
        Route("/oauth/authorize", authorize, methods=["GET"]),
        Route("/oauth/poll", poll, methods=["POST"]),
        Route("/oauth/token", token, methods=["POST"]),
        Route("/oauth/revoke", revoke, methods=["POST"]),
    ]
