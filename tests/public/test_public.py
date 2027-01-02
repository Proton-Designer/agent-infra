"""The public endpoint: allowlisted routes, RFC 9728 metadata, 401 shape, tier + audience checks."""

import json
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from hub.app import create_app
from hub.config import Settings
from hub.mcp import owner_view, tools
from hub.public.app import (
    PRM_PATH,
    SCOPES_SUPPORTED,
    PublicConfigError,
    create_public_app,
    public_origin,
)
from tests.auth.conftest import Hub

ORIGIN = "https://hub-public.example.com"
RESOURCE = f"{ORIGIN}/mcp"
BRAIN = f"{ORIGIN}/brain/mcp"


class Rig:
    private: httpx.AsyncClient

    def __init__(self, hub, app, client, brain_calls, state):
        self.hub, self.app, self.client = hub, app, client
        self.brain_calls, self.state = brain_calls, state

    def h(self, token, **extra):
        return {"Authorization": f"Bearer {token}", **extra}

    async def agent(self, id, tier, audience=None, kind=None):
        from hub.agents import service
        from hub.auth import scopes as sc

        scopes = sorted(
            sc.TIER_MAX_SCOPES[tier] - {"agents:spawn", "auth:introspect"} - sc.BY_OWNER_ONLY
        )
        made = await service.create_permanent(
            self.hub.db,
            "test",
            id=id,
            kind=kind or ("chatgpt" if tier == "public" else "claude_code"),
            tier=tier,
            scopes=scopes,
        )
        if audience:
            async with self.hub.db.write() as c:
                await c.execute("UPDATE tokens SET audience=? WHERE agent_id=?", (audience, id))
        return made.token


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    settings = Settings(
        db_path=str(tmp_path / "hub.db"),
        reaper_interval_s=0,
        public_enabled=True,
        public_allow_loopback=True,
        public_port=0,
        public_base_url=ORIGIN,
        public_rate_per_min=1000,
    )
    app = create_app(settings)
    brain_calls: list[httpx.Request] = []
    state = {"status": 200}

    def brain(req: httpx.Request) -> httpx.Response:
        brain_calls.append(req)
        return httpx.Response(
            state["status"],
            stream=httpx.ByteStream(b'{"result": "ok"}'),
            headers={"content-type": "application/json", "x-secret": "no"},
        )

    async with app.router.lifespan_context(app):
        public = create_public_app(
            app, settings, app.state.public_mcp,
            brain_client=httpx.AsyncClient(transport=httpx.MockTransport(brain)),
        )  # fmt: skip
        hub_client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=public), base_url=ORIGIN)
        async with client, hub_client:
            hub = Hub(hub_client, app.state.db, "", app)
            r = Rig(hub, public, client, brain_calls, state)
            r.private = hub_client
            yield r


def names(res):
    return sorted(t.name for t in res.tools)


# ---------------------------------------------------------------- routes
@pytest.mark.guard
async def test_only_the_documented_paths_exist(rig):
    tok = await rig.agent("pub", "public")
    for path in ["/", "/healthz", "/readyz", "/docs", "/openapi.json", "/v1/agents", "/v1/goals", "/v1/goals/x",
                 "/v1/inbox", "/v1/auth/introspect", "/internal/cache/clear", "/admin", "/mcp/", "/mcp/x", "/brain",
                 "/brain/", "/brain/mcp/x", PRM_PATH + "/x", "/.well-known/oauth-authorization-server", "//mcp"]:  # fmt: skip
        for headers in ({}, rig.h(tok)):
            for method in ("GET", "POST", "PUT", "DELETE"):
                r = await rig.client.request(method, path, headers=headers)
                assert r.status_code in (404, 405), (method, path, r.status_code)
                assert r.status_code == 404 or path in ("/mcp/", "//mcp"), (method, path)
    assert {r.path for r in rig.app.routes} == {
        "/mcp", PRM_PATH, PRM_PATH + "/mcp", "/brain/mcp", PRM_PATH + "/brain/mcp",
        "/a/{slug}/mcp", PRM_PATH + "/a/{slug}/mcp", "/a/{slug}/brain/mcp", PRM_PATH + "/a/{slug}/brain/mcp",
        "/os", "/os/{rest:path}", "/dashboard", "/dashboard/{rest:path}",
    }  # fmt: skip
    # the console paths exist on the public host only as the PIN-gated passthrough: without a session they redirect to /os/login
    for path in ["/dashboard", "/dashboard/work", "/dashboard/setup", "/dashboard/fragments/setup", "/dashboard/work/goals", "/dashboard/channels", "/dashboard/channels/room-general", "/dashboard/channels/room-general/post", "/dashboard/fragments/bridges", "/dashboard/login", "/dashboard/security"]:  # fmt: skip
        for headers in ({}, rig.h(tok)):  # a bearer token is not a console session
            for method in ("GET", "POST"):
                r = await rig.client.request(method, path, headers=headers)
                assert r.status_code == 303 and r.headers["location"] == "/os/login", (
                    method,
                    path,
                    r.status_code,
                )


async def test_the_private_app_never_serves_the_public_host_paths_it_does_not_have(rig):
    # the public app is a separate ASGI app: the private one still has its dashboard etc.
    assert (await rig.private.get("/v1/agents")).status_code == 401
    assert (await rig.client.get("/v1/agents")).status_code == 404


# ---------------------------------------------------------------- protected resource metadata (RFC 9728)
async def test_protected_resource_metadata_documents(rig):
    for path, resource in (
        (PRM_PATH, ORIGIN),  # RFC 9728: the bare document describes the origin itself
        (PRM_PATH + "/mcp", RESOURCE),
        (PRM_PATH + "/brain/mcp", BRAIN),
    ):
        r = await rig.client.get(path)  # no auth needed
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
        doc = r.json()
        assert doc == {
            "resource": resource,
            "authorization_servers": [],  # no authorization server until TASK-023 is switched on
            "scopes_supported": SCOPES_SUPPORTED,
            "bearer_methods_supported": ["header"],
            "resource_name": "Agent Hub (public)",
        }
        assert (await rig.client.head(path)).status_code == 200
        assert (await rig.client.post(path)).status_code == 405
    assert "brain:read_content" not in SCOPES_SUPPORTED and "admin" not in SCOPES_SUPPORTED


async def test_the_hubs_own_authorization_server_is_advertised_only_when_enabled(tmp_path):
    settings = Settings(db_path=str(tmp_path / "a.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True, public_port=0,
                        public_base_url=ORIGIN, public_oauth_enabled=True)  # fmt: skip
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        public = create_public_app(app, settings, app.state.public_mcp)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public), base_url=ORIGIN
        ) as c:
            assert (await c.get(PRM_PATH + "/mcp")).json()["authorization_servers"] == [ORIGIN]


async def test_authorization_servers_come_from_settings(tmp_path):
    s = Settings.model_validate(
        {"db_path": str(tmp_path / "x.db"), "public_enabled": True, "public_base_url": ORIGIN,
         "public_authorization_servers": "https://auth.example.com, https://b.example.com"}
    )  # fmt: skip
    assert s.public_authorization_servers == ["https://auth.example.com", "https://b.example.com"]
    for bad in (
        "http://hub.example.com",
        "https://hub.example.com/x",
        "",
        "https://h.example.com?x=1",
    ):
        with pytest.raises(PublicConfigError):
            public_origin(Settings(public_base_url=bad))


# ---------------------------------------------------------------- 401 shape (MCP authorization spec 2026-07-28)
async def test_missing_or_bad_token_gets_401_with_resource_metadata(rig):
    meta = f'resource_metadata="{ORIGIN}{PRM_PATH}/mcp"'
    r = await rig.client.post("/mcp", json={})
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == f'Bearer {meta}, scope="hub:read"'
    for hdrs in (
        {"Authorization": "Bearer ahk_nope"},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer"},
    ):
        r = await rig.client.post("/mcp", json={}, headers=hdrs)
        assert r.status_code == 401
        challenge = r.headers["www-authenticate"]
        assert challenge.startswith("Bearer ") and meta in challenge
        if "ahk_nope" in str(hdrs):
            assert 'error="invalid_token"' in challenge
    r = await rig.client.post("/brain/mcp", json={})
    assert f'resource_metadata="{ORIGIN}{PRM_PATH}/brain/mcp"' in r.headers["www-authenticate"]
    assert "ahk_nope" not in r.text


async def test_tokens_in_the_query_string_are_ignored(rig):
    tok = await rig.agent("pub", "public")
    for q in ("access_token", "token", "api_key"):
        r = await rig.client.post(f"/mcp?{q}={tok}", json={})
        assert r.status_code == 401


# ---------------------------------------------------------------- tier and audience
async def test_owner_and_local_tokens_are_refused_here_and_audited(rig):
    local = await rig.agent("loc", "local")
    owner_row = await rig.agent("pub", "public")
    for path in ("/mcp", "/brain/mcp"):
        r = await rig.client.post(path, json={}, headers=rig.h(local))
        assert r.status_code == 401 and 'error="invalid_token"' in r.headers["www-authenticate"]
    assert rig.brain_calls == []  # never reached brain-mcp
    row = await rig.hub.db.fetchone(
        "SELECT detail FROM audit_log WHERE action='auth.deny' ORDER BY rowid DESC LIMIT 1"
    )
    assert "tier_not_public" in row["detail"]
    assert owner_row  # (a public token is fine: next tests)


async def test_audience_bound_tokens_work_only_on_their_own_resource(rig):
    mcp_tok = await rig.agent("a1", "public", audience=RESOURCE)
    other = await rig.agent("a2", "external", audience="https://elsewhere.example.com/mcp")
    brain_tok = await rig.agent("a3", "public", audience=BRAIN)
    init = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
    hdr = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    ok = await rig.client.post("/mcp", json=init, headers=rig.h(mcp_tok, **hdr))
    assert ok.status_code == 200
    assert (
        await rig.client.post("/mcp", json=init, headers=rig.h(other, **hdr))
    ).status_code == 401
    # a token for the hub resource is not good on the brain resource, and vice versa
    assert (
        await rig.client.post("/brain/mcp", json=init, headers=rig.h(mcp_tok))
    ).status_code == 401
    assert (
        await rig.client.post("/mcp", json=init, headers=rig.h(brain_tok, **hdr))
    ).status_code == 401
    assert (
        await rig.client.post("/brain/mcp", json=init, headers=rig.h(brain_tok))
    ).status_code == 200
    # and an audience-bound token is refused on the private endpoint (RFC 8707: not for this resource)
    assert (await rig.private.get("/v1/agents", headers=rig.h(mcp_tok))).status_code == 401
    # a static (audience-less) public token still works on both
    static = await rig.agent("a4", "public")
    assert (
        await rig.client.post("/mcp", json=init, headers=rig.h(static, **hdr))
    ).status_code == 200
    assert (await rig.private.get("/v1/agents", headers=rig.h(static))).status_code == 200


# ---------------------------------------------------------------- tools
async def session(rig, token):
    http = httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=rig.app),
        base_url=ORIGIN,
        headers={"authorization": f"Bearer {token}"},
    )
    return http


async def test_voice_on_the_public_endpoint_gets_only_the_voice_tools(rig):
    tok = await rig.agent("v", "public", kind="voice")
    async with (
        await session(rig, tok) as http,
        streamable_http_client(RESOURCE, http_client=http) as (r, w),
        ClientSession(r, w) as s,
    ):
        await s.initialize()
        assert names(await s.list_tools()) == ["read_inbox", "send", "wait_for_message"]
        assert (await s.call_tool("whoami", {})).is_error


async def test_gemini_on_the_public_endpoint_gets_gemini_safe_schemas(rig):
    """2026-11-23: the public /mcp served kind `gemini` the plain reduced schemas (anyOf, title, default...), so the Gemini app
    bound none of the tools. Gemini only ever reaches the hub here, so the Gemini routing must apply on this endpoint."""
    from tests.mcp.test_gemini import FORBIDDEN, keys

    reduced = sorted(n for n, s in tools.REGISTRY.items() if s.public)
    tok = await rig.agent("gem", "public", kind="gemini")
    http = await session(rig, tok)
    async with http:
        async with streamable_http_client(RESOURCE, http_client=http) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                listed = await s.list_tools()
                assert names(listed) == reduced
                for t in listed.tools:
                    assert not keys(t.input_schema) & FORBIDDEN, t.name
                    assert t.output_schema is None
                    if (
                        t.annotations and t.annotations.read_only_hint
                    ):  # else Gemini badges reads "Destructive"
                        assert t.annotations.destructive_hint is False, t.name
                who = await s.call_tool("whoami", {})
                assert "gem" in str(who.content[0].model_dump())
    pub = await rig.agent("pub2", "public")  # other public clients keep the exact schemas
    http = await session(rig, pub)
    async with http:
        async with streamable_http_client(RESOURCE, http_client=http) as (r, w):
            async with ClientSession(r, w) as s:
                await s.initialize()
                listed = await s.list_tools()
                assert any("anyOf" in json.dumps(t.input_schema) for t in listed.tools)


async def test_public_and_external_tokens_see_the_reduced_tool_set_only(rig):
    reduced = sorted(n for n, s in tools.REGISTRY.items() if s.public)
    full = sorted(tools.REGISTRY)
    assert reduced != full and "spawn_child" not in reduced  # the sets really differ
    for ident, tier in (("pub", "public"), ("ext", "external")):
        tok = await rig.agent(ident, tier)
        http = await session(rig, tok)
        async with http:
            async with streamable_http_client(RESOURCE, http_client=http) as (r, w):
                async with ClientSession(r, w) as s:
                    await s.initialize()
                    assert names(await s.list_tools()) == reduced
                    assert not set(owner_view.GATED) & set(names(await s.list_tools()))
                    who = await s.call_tool("whoami", {})
                    assert ident in str(who.content[0].model_dump())  # identity is the token's
    for hidden in set(full) - set(reduced):
        assert hidden not in reduced


# ---------------------------------------------------------------- limits and host
async def test_public_requests_are_rate_limited_per_agent(rig):
    rig.app.state.public_gate.limiter.limit = 3
    tok = await rig.agent("pub", "public")
    other = await rig.agent("pub2", "public")
    codes = [
        (await rig.client.post("/brain/mcp", json={}, headers=rig.h(tok))).status_code
        for _ in range(5)
    ]
    assert codes == [200, 200, 200, 429, 429]
    r = await rig.client.post("/brain/mcp", json={}, headers=rig.h(tok))
    assert int(r.headers["retry-after"]) >= 1
    assert (await rig.client.post("/brain/mcp", json={}, headers=rig.h(other))).status_code == 200


async def test_oversized_bodies_are_refused(rig):
    tok = await rig.agent("pub", "public")
    big = b"x" * 70_000
    r = await rig.client.post(
        "/brain/mcp", content=big, headers=rig.h(tok, **{"Content-Type": "application/json"})
    )
    assert r.status_code == 413 and rig.brain_calls == []
    r = await rig.client.post(
        "/mcp",
        content=big,
        headers=rig.h(
            tok,
            **{"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        ),
    )
    assert r.status_code == 413


async def test_the_public_host_is_required_for_tunnel_traffic_loopback_names_only_for_local_peers(
    rig,
):
    tok = await rig.agent("pub", "public")
    for path in ("/mcp", "/brain/mcp", PRM_PATH):
        r = await rig.client.get(path, headers={**rig.h(tok), "Host": "evil.example.com"})
        assert r.status_code == 404, path
    # a local peer (tests, tailnet) may use a loopback name...
    for host in ("127.0.0.1:8720", "localhost:8720", "[::1]:8720"):
        assert (await rig.client.get(PRM_PATH, headers={"Host": host})).status_code == 200, host
    # ...but not when the request came through the tunnel (forwarded headers present)
    for hdr in (
        {"X-Forwarded-For": "203.0.113.9"},
        {"CF-Connecting-IP": "203.0.113.9"},
        # Tailscale Funnel (ADR 0010): any one of the headers tailscaled sets is enough
        {"Tailscale-Funnel-Request": "?1"},
        {"X-Forwarded-Host": "mini.tail1234.ts.net"},
        {"X-Forwarded-Proto": "https"},
        {
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Host": "mini.tail1234.ts.net",
            "X-Forwarded-Proto": "https",
            "Tailscale-Funnel-Request": "?1",
        },
    ):
        r = await rig.client.get(PRM_PATH, headers={"Host": "127.0.0.1:8720", **hdr})
        assert r.status_code == 404, hdr
        r = await rig.client.get(PRM_PATH, headers={"Host": "hub-public.example.com", **hdr})
        assert r.status_code == 200  # the public host is always fine
    # and not from a non-loopback peer
    remote = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=rig.app, client=("198.51.100.7", 1234)),
        base_url="http://127.0.0.1:8720",
    )
    async with remote:
        assert (await remote.get(PRM_PATH)).status_code == 404


async def test_production_default_has_no_trusted_loopback_caller_on_the_public_app(tmp_path):
    """Review S3: trust by absence of headers is not enough. With HUB_PUBLIC_ALLOW_LOOPBACK off (the
    default) the public app refuses loopback Host names and does not exempt a direct loopback peer from
    the failed-auth limiter, so a Funnel relay that lost its proxy headers gains nothing."""
    settings = Settings(
        db_path=str(tmp_path / "p.db"), reaper_interval_s=0, public_enabled=True, public_port=0,
        public_base_url=ORIGIN,
    )  # fmt: skip
    assert settings.public_allow_loopback is False
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        public = create_public_app(app, settings, app.state.public_mcp)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public), base_url=ORIGIN
        ) as c:
            for host in ("127.0.0.1:8720", "localhost:8720", "[::1]:8720"):
                assert (await c.get(PRM_PATH, headers={"Host": host})).status_code == 404, host
            assert (await c.get(PRM_PATH)).status_code == 200  # the public host still works
            # a burst of bad tokens from a loopback peer WITHOUT proxy headers is limited, not exempt
            codes = [
                (
                    await c.post("/mcp", json={}, headers={"Authorization": f"Bearer ahk_bad{i}"})
                ).status_code
                for i in range(15)
            ]
            assert set(codes) == {401}  # per-token keys: each bad token is its own budget...
            same = [
                (
                    await c.post("/mcp", json={}, headers={"Authorization": "Bearer ahk_samebad"})
                ).status_code
                for _ in range(15)
            ]
            assert 429 in same, same  # ...but one token repeated is throttled even from loopback


async def test_with_loopback_allowed_a_local_caller_is_exempt_as_before(rig):
    same = [
        (
            await rig.client.post("/mcp", json={}, headers={"Authorization": "Bearer ahk_samebad"})
        ).status_code
        for _ in range(15)
    ]
    assert 429 not in same  # positive control: the exemption is what the production default removes


async def test_each_resource_challenges_with_its_own_scope(rig):
    r = await rig.client.post("/mcp", json={})
    assert 'scope="hub:read"' in r.headers["www-authenticate"]
    r = await rig.client.post("/brain/mcp", json={})
    assert 'scope="brain:read"' in r.headers["www-authenticate"]


# ---------------------------------------------------------------- brain proxy
async def test_brain_proxy_forwards_validated_requests_only_and_filters_headers(rig):
    tok = await rig.agent("pub", "public")
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    r = await rig.client.post(
        "/brain/mcp", json=body, headers=rig.h(tok, **{"X-Evil": "1", "Cookie": "a=b"})
    )
    assert r.status_code == 200 and r.json() == {"result": "ok"}
    assert "x-secret" not in r.headers  # upstream headers are allowlisted
    up = rig.brain_calls[-1]
    assert str(up.url) == "http://127.0.0.1:8710/mcp" and json.loads(up.content) == body
    assert up.headers["authorization"] == f"Bearer {tok}"
    assert "x-evil" not in up.headers and "cookie" not in up.headers
    # client-supplied resource assertions never pass; with no service token configured the hub adds none
    assert "x-hub-resource" not in up.headers and "x-hub-proxy-key" not in up.headers
    assert (await rig.client.get("/brain/mcp", headers=rig.h(tok))).status_code == 405
    assert (await rig.client.delete("/brain/mcp", headers=rig.h(tok))).status_code == 405
    rig.state["status"] = 401
    r = await rig.client.post("/brain/mcp", json=body, headers=rig.h(tok))
    assert r.status_code == 401 and f"{PRM_PATH}/brain/mcp" in r.headers["www-authenticate"]
    assert re.search(r'error="invalid_token"', r.headers["www-authenticate"])


async def test_brain_unreachable_is_a_502_without_detail(tmp_path):
    settings = Settings(
        db_path=str(tmp_path / "h.db"),
        reaper_interval_s=0,
        public_enabled=True,
        public_allow_loopback=True,
        public_port=0,
        public_base_url=ORIGIN,
    )
    app = create_app(settings)

    def boom(req):
        raise httpx.ConnectError("connection refused to 10.0.0.9:8710")

    async with app.router.lifespan_context(app):
        public = create_public_app(
            app,
            settings,
            app.state.public_mcp,
            brain_client=httpx.AsyncClient(transport=httpx.MockTransport(boom)),
        )
        r = Rig(Hub(httpx.AsyncClient(), app.state.db, "", app), public, None, [], {})
        tok = await r.agent("pub", "public")
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=public), base_url=ORIGIN
        ) as c:
            resp = await c.post("/brain/mcp", json={}, headers=r.h(tok))
    assert resp.status_code == 502 and "10.0.0.9" not in resp.text


def test_public_is_off_by_default_and_has_a_loopback_only_port():
    s = Settings()
    assert s.public_enabled is False and s.public_port == 8720


async def test_the_hub_starts_the_public_app_on_its_own_loopback_port(tmp_path):
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    settings = Settings(db_path=str(tmp_path / "h.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True,
                        public_base_url=ORIGIN, public_port=port)  # fmt: skip
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}") as c:
            for _ in range(50):
                try:
                    r = await c.get(PRM_PATH)
                    break
                except httpx.ConnectError:
                    import asyncio

                    await asyncio.sleep(0.1)
            assert r.status_code == 200 and r.json()["resource"] == ORIGIN  # bare = the origin
            assert (await c.get("/v1/agents")).status_code == 404
            r = await c.get("/dashboard")
            assert (
                r.status_code == 303 and r.headers["location"] == "/os/login"
            )  # the console is behind the PIN (TASK-104)
            assert (await c.post("/mcp", json={})).status_code == 401
    async with httpx.AsyncClient() as c2:  # stopped with the hub
        with pytest.raises(httpx.ConnectError):
            await c2.get(f"http://127.0.0.1:{port}{PRM_PATH}")


async def test_the_proxy_vouches_for_the_public_brain_resource_with_the_service_key(rig, tmp_path):
    key = tmp_path / "svc.token"
    key.write_text("ahk_servicetokenvalue")
    key.chmod(0o600)
    gate = rig.app.state.public_gate
    gate.s = gate.s.model_copy(update={"brain_service_token_file": str(key)})
    tok = await rig.agent("pub", "public")
    await rig.client.post("/brain/mcp", json={}, headers=rig.h(tok, **{"X-Hub-Resource": "forged"}))
    up = rig.brain_calls[-1]
    assert up.headers["x-hub-resource"] == BRAIN  # overwritten, not the client's value
    assert up.headers["x-hub-proxy-key"] == "ahk_servicetokenvalue"
    key.chmod(0o644)  # a loose key file is not used
    gate._brain_key = None
    await rig.client.post("/brain/mcp", json={}, headers=rig.h(tok))
    assert "x-hub-proxy-key" not in rig.brain_calls[-1].headers


async def test_a_page_opened_without_a_session_is_kept_for_after_the_pin(rig):
    page = {"accept": "text/html,application/xhtml+xml"}
    for path, to in (
        ("/dashboard", "/os/login"),
        ("/dashboard/login", "/os/login"),
        ("/dashboard/work", "/os/login?next=/dashboard/work"),
        ("/dashboard/%2e%2e/v1/agents", "/os/login"),
    ):
        r = await rig.client.get(path, headers=page)
        assert r.status_code == 303 and r.headers["location"] == to, path
