"""The OAuth 2.1 authorization server on the public app (TASK-023)."""

import base64
import hashlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from hub.agents import brain_defaults
from hub.agents import service as agents
from hub.app import create_app
from hub.config import Settings
from hub.oauth import cimd, families, service
from hub.public.app import create_public_app
from tests.auth.conftest import Hub
from tests.public.fake_brain import fake_brain

ORIGIN = "https://hub-public.example.com"
CLIENT = "https://claude.example.org/oauth/client.json"
CB = "https://claude.example.org/callback"
VERIFIER = "v" * 50
CHALLENGE = (
    base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b"=").decode()
)
INIT = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
MCP_HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


class Clock:
    """Free-running by default (each read advances `step`), so most tests never hit a rate limit."""

    def __init__(self):
        self.t, self.step = 1000.0, 7.0

    def __call__(self):
        self.t += self.step
        return self.t

    def advance(self, seconds):
        self.t += seconds


class Rig:
    served: dict
    public: object
    clock: Clock
    brain_took: list[str]

    def __init__(self, hub, client, private, fetched):
        self.hub, self.client, self.private, self.fetched = hub, client, private, fetched

    def params(self, **over):
        p = {"response_type": "code", "client_id": CLIENT, "redirect_uri": CB, "state": "st4te",
             "code_challenge": CHALLENGE, "code_challenge_method": "S256", "scope": "hub:read",
             "resource": f"{ORIGIN}/mcp"}  # fmt: skip
        p.update(over)
        return {k: v for k, v in p.items() if v is not None}

    async def start(self, **over):
        """GET /oauth/authorize -> (request id, page secret)."""
        r = await self.client.get("/oauth/authorize", params=self.params(**over))
        assert r.status_code == 200, r.text
        row = await self.hub.db.fetchone(
            "SELECT id FROM oauth_requests ORDER BY created_at DESC, id DESC LIMIT 1"
        )
        text = r.text
        secret = text.split('data-secret="')[1].split('"')[0]
        return row["id"], secret, text

    async def poll(self, rid, secret):
        r = await self.client.post("/oauth/poll", json={"id": rid, "secret": secret})
        return r.json()

    async def approve(self, rid, scopes=("hub:read", "hub:send"), kind="claude_app"):
        return await service.approve(self.hub.db, "ayman", rid, list(scopes), kind)

    async def code(self, rid, secret):
        out = await self.poll(rid, secret)
        return parse_qs(urlsplit(out["redirect"]).query)["code"][0]

    async def exchange(self, code, **over):
        f = {"grant_type": "authorization_code", "code": code, "client_id": CLIENT, "redirect_uri": CB,
             "code_verifier": VERIFIER, "resource": f"{ORIGIN}/mcp"}  # fmt: skip
        f.update(over)
        return await self.client.post(
            "/oauth/token", data={k: v for k, v in f.items() if v is not None}
        )

    async def tokens(self, **over):
        rid, secret, _ = await self.start(**over)
        await self.approve(rid)
        r = await self.exchange(await self.code(rid, secret))
        assert r.status_code == 200, r.text
        return r.json()


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    settings = Settings(db_path=str(tmp_path / "hub.db"), reaper_interval_s=0, public_enabled=True, public_allow_loopback=True, public_port=0,
                        public_base_url=ORIGIN, public_oauth_enabled=True, public_rate_per_min=1000)  # fmt: skip
    app = create_app(settings)
    fetched: list[str] = []
    served = {"name": "Example <b>Client</b>", "uris": [CB]}

    async def fetch(client_id):
        fetched.append(client_id)
        if client_id != CLIENT:
            raise cimd.ClientMetadataError("unknown client")
        return {
            "client_id": CLIENT,
            "client_name": served["name"],
            "redirect_uris": list(served["uris"]),
        }

    async with app.router.lifespan_context(app):
        from hub.agents import service as agents
        from hub.auth import scopes as sc

        owner = await agents.create_permanent(app.state.db, None, id="ayman", kind="human", tier="owner",
                                              scopes=sorted(sc.ALL_SCOPES), allow_owner=True)  # fmt: skip
        clock = Clock()
        brain, took = await fake_brain(app, ORIGIN)
        public = create_public_app(
            app, settings, app.state.public_mcp, brain, client_fetcher=fetch, oauth_clock=clock
        )
        private = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=public), base_url=ORIGIN)
        async with client, private:
            r = Rig(Hub(private, app.state.db, owner.token, app), client, private, fetched)
            r.served = served
            r.public, r.clock, r.brain_took = public, clock, took
            yield r


# ---------------------------------------------------------------- metadata
async def test_authorization_server_metadata(rig):
    r = await rig.client.get("/.well-known/oauth-authorization-server")
    assert r.status_code == 200
    d = r.json()
    assert d["issuer"] == ORIGIN and d["authorization_endpoint"] == f"{ORIGIN}/oauth/authorize"
    assert (
        d["token_endpoint"] == f"{ORIGIN}/oauth/token"
        and d["revocation_endpoint"] == f"{ORIGIN}/oauth/revoke"
    )
    assert d["code_challenge_methods_supported"] == ["S256"] and d["response_types_supported"] == [
        "code"
    ]
    assert d["client_id_metadata_document_supported"] is True
    assert d["registration_endpoint"] == f"{ORIGIN}/oauth/register"
    assert d["token_endpoint_auth_methods_supported"] == [
        "none", "client_secret_post", "client_secret_basic",
    ]  # fmt: skip
    assert d["authorization_response_iss_parameter_supported"] is True
    prm = (await rig.client.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert prm["authorization_servers"] == [ORIGIN]
    paths = {r.path for r in rig.public.routes}  # type: ignore[attr-defined]
    assert {
        "/oauth/authorize",
        "/oauth/token",
        "/oauth/poll",
        "/oauth/revoke",
        "/oauth/register",
    } <= paths


# ---------------------------------------------------------------- the full flow
async def test_full_code_flow_with_pkce_owner_approval_audience_and_refresh_rotation(rig):
    rid, secret, page = await rig.start()
    assert (
        "Example &lt;b&gt;Client&lt;/b&gt;" in page and rid[-6:] in page
    )  # escaped, with the approval code
    assert (await rig.poll(rid, secret))[
        "status"
    ] == "pending"  # no owner yet: no code, no redirect
    assert rig.fetched == [CLIENT]
    agent_id = await rig.approve(rid)
    done = await rig.poll(rid, secret)
    redirect = urlsplit(done["redirect"])
    q = parse_qs(redirect.query)
    assert f"{redirect.scheme}://{redirect.netloc}{redirect.path}" == CB
    assert q["state"] == ["st4te"] and q["iss"] == [ORIGIN] and "code" in q
    assert (await rig.poll(rid, secret)).get("redirect") is None  # the code is handed out once
    r = await rig.exchange(q["code"][0])
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    tok = r.json()
    assert (
        tok["token_type"] == "Bearer"
        and tok["expires_in"] == 3600
        and tok["scope"] == "hub:read hub:send"
    )
    # the connector is a public-tier agent; its access token is bound to the public resource
    row = await rig.hub.db.fetchone(
        "SELECT trust_tier, kind, display_name FROM agents WHERE id=?", (agent_id,)
    )
    assert row["trust_tier"] == "public" and agent_id.startswith("oauth-claude-example-org-")
    aud = await rig.hub.db.fetchone(
        "SELECT audience FROM tokens WHERE agent_id=? AND audience IS NOT NULL", (agent_id,)
    )
    assert aud["audience"] == f"{ORIGIN}/mcp"
    hdr = {"Authorization": f"Bearer {tok['access_token']}", **MCP_HDR}
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code == 200
    assert (
        await rig.client.post("/brain/mcp", json=INIT, headers=hdr)
    ).status_code == 401  # wrong resource
    assert (
        await rig.private.get(
            "/v1/agents", headers={"Authorization": f"Bearer {tok['access_token']}"}
        )
    ).status_code == 401
    # no secrets at rest
    dump = json.dumps([dict(r) for r in await rig.hub.db.fetchall("SELECT * FROM oauth_requests")] +
                      [dict(r) for r in await rig.hub.db.fetchall("SELECT * FROM oauth_refresh")])  # fmt: skip
    for secret_value in (q["code"][0], tok["refresh_token"], secret, tok["access_token"]):
        assert secret_value not in dump
    # refresh rotates: the new pair works, the old refresh token is dead and its reuse kills the chain
    r2 = await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": CLIENT,
        },
    )
    assert r2.status_code == 200
    tok2 = r2.json()
    assert (
        tok2["refresh_token"] != tok["refresh_token"]
        and tok2["access_token"] != tok["access_token"]
    )
    hdr2 = {"Authorization": f"Bearer {tok2['access_token']}", **MCP_HDR}
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr2)).status_code == 200
    reuse = await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": CLIENT,
        },
    )
    assert reuse.status_code == 400 and reuse.json()["error"] == "invalid_grant"
    assert (
        await rig.client.post("/mcp", json=INIT, headers=hdr2)
    ).status_code == 401  # chain revoked
    again = await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok2["refresh_token"],
            "client_id": CLIENT,
        },
    )
    assert again.status_code == 400


# ---------------------------------------------------------------- refusals at the token endpoint
async def issued(rig, **over):
    rid, secret, _ = await rig.start(**over)
    await rig.approve(rid)
    return await rig.code(rid, secret)


async def test_wrong_verifier_redirect_client_resource_and_replay_are_refused(rig):
    cases = [
        ({"code_verifier": "w" * 50}, "invalid_grant"),
        ({"code_verifier": "short"}, "invalid_grant"),
        ({"redirect_uri": "https://claude.example.org/other"}, "invalid_grant"),
        ({"client_id": "https://evil.example.org/client.json"}, "invalid_grant"),
        ({"resource": "https://elsewhere.example.com/mcp"}, "invalid_target"),
    ]
    for over, error in cases:
        code = await issued(rig)
        r = await rig.exchange(code, **over)
        assert r.status_code == 400 and r.json()["error"] == error, over
        assert (await rig.exchange(code)).status_code == 400, (
            over
        )  # the failed attempt burnt the code
    assert (await rig.exchange("not-a-code")).json()["error"] == "invalid_grant"
    # replay of a redeemed code revokes what it produced
    code = await issued(rig)
    first = await rig.exchange(code)
    assert first.status_code == 200
    hdr = {"Authorization": f"Bearer {first.json()['access_token']}", **MCP_HDR}
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code == 200
    assert (await rig.exchange(code)).status_code == 400
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code == 401


async def test_codes_expire_and_unsupported_grants_and_query_strings_are_refused(rig):
    code = await issued(rig)
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE oauth_requests SET code_expires_at='2000-01-01T00:00:00.000Z'")
    assert (await rig.exchange(code)).json()["error"] == "invalid_grant"
    r = await rig.client.post(
        "/oauth/token", data={"grant_type": "password", "username": "a", "password": "b"}
    )
    assert r.json()["error"] == "unsupported_grant_type"
    code = await issued(rig)
    q = {
        "grant_type": "authorization_code",
        "code": code,
        "client_id": CLIENT,
        "redirect_uri": CB,
        "code_verifier": VERIFIER,
    }
    assert (
        await rig.client.post("/oauth/token", params=q)
    ).status_code == 400  # parameters only in the body
    assert (await rig.client.get("/oauth/token", params=q)).status_code == 405
    assert (await rig.client.post("/oauth/token", json=q)).status_code == 400  # not form-encoded


# ---------------------------------------------------------------- refusals at /authorize
async def test_authorize_validates_client_redirect_pkce_and_resource(rig):
    # untrusted redirect: shown, never redirected
    for over in ({"redirect_uri": "https://evil.example.org/cb"}, {"redirect_uri": None}, {"client_id": "http://x.example.org/c.json"},
                 {"client_id": "https://unknown.example.org/c.json"}, {"client_id": None}):  # fmt: skip
        r = await rig.client.get(
            "/oauth/authorize", params=rig.params(**over), follow_redirects=False
        )
        assert r.status_code == 400 and "location" not in r.headers, over
    # once the redirect is trusted, problems come back as OAuth errors on it
    for over, error in (({"code_challenge": None}, "invalid_request"), ({"code_challenge_method": "plain"}, "invalid_request"),
                        ({"code_challenge_method": None}, "invalid_request"), ({"response_type": "token"}, "unsupported_response_type"),
                        ({"resource": "https://elsewhere.example.com/mcp"}, "invalid_target"), ({"code_challenge": "short"}, "invalid_request")):  # fmt: skip
        r = await rig.client.get(
            "/oauth/authorize", params=rig.params(**over), follow_redirects=False
        )
        assert r.status_code == 302, over
        q = parse_qs(urlsplit(r.headers["location"]).query)
        assert q["error"] == [error] and q["state"] == ["st4te"] and q["iss"] == [ORIGIN], over
    # the origin and the brain URL are acceptable resources (spec examples); the audience is canonical
    await rig.start(resource=ORIGIN)
    row = await rig.hub.db.fetchone(
        "SELECT resource FROM oauth_requests ORDER BY created_at DESC LIMIT 1"
    )
    assert row["resource"] == f"{ORIGIN}/mcp"
    await rig.start(resource=f"{ORIGIN}/brain/mcp")
    row = await rig.hub.db.fetchone(
        "SELECT resource FROM oauth_requests ORDER BY created_at DESC, id DESC LIMIT 1"
    )
    assert row["resource"] == f"{ORIGIN}/brain/mcp"


async def test_pending_is_capped_per_client_and_address_evicting_the_oldest_not_locking_out(rig):
    ids = []
    for _ in range(service.MAX_PENDING_PER_CLIENT + 2):  # the same client keeps asking
        rid, secret, _ = await rig.start()
        ids.append((rid, secret))
    pend = await rig.hub.db.fetchall("SELECT id FROM oauth_requests WHERE status='pending'")
    assert len(pend) == service.MAX_PENDING_PER_CLIENT
    assert (await rig.poll(*ids[0]))["status"] == "expired"  # the oldest was evicted...
    assert (await rig.poll(*ids[-1]))["status"] == "pending"  # ...the newest is live: no lock-out
    await rig.approve(ids[-1][0])  # and a legitimate approval still works


async def test_global_pending_backstop(rig, monkeypatch):
    monkeypatch.setattr(service, "MAX_PENDING", 2)
    monkeypatch.setattr(service, "MAX_PENDING_PER_CLIENT", 10)
    monkeypatch.setattr(service, "MAX_PENDING_PER_IP", 10)
    await rig.start()
    await rig.start()
    r = await rig.client.get("/oauth/authorize", params=rig.params(), follow_redirects=False)
    assert r.status_code == 302 and parse_qs(urlsplit(r.headers["location"]).query)["error"] == [
        "temporarily_unavailable"
    ]


# ---------------------------------------------------------------- rate limits (review of 7e1b91a)
async def test_a_request_can_be_polled_for_many_minutes_without_a_terminal_state(rig):
    rig.clock.step = 0  # now time only moves when the test says so
    rid, secret, _ = await rig.start()
    for i in range(
        300
    ):  # 10 minutes of 2 s polls (> the 90 s the review asked for), with traffic in between
        rig.clock.advance(2)
        r = await rig.client.post("/oauth/poll", json={"id": rid, "secret": secret})
        assert r.status_code == 200 and r.json()["status"] == "pending", i
        if i % 15 == 0:
            await rig.client.get(
                "/oauth/authorize", params=rig.params(client_id="https://other.example.org/c.json")
            )  # other traffic
            await rig.client.post(
                "/oauth/token", data={"grant_type": "authorization_code", "code": "x"}
            )
    # the approval is picked up on the very next poll
    await rig.approve(rid)
    out = await rig.poll(rid, secret)
    assert out["status"] == "approved" and "code=" in out["redirect"]


async def test_poll_flood_is_limited_per_request_and_is_not_terminal_and_does_not_starve_other_budgets(
    rig,
):
    rig.clock.step = 0
    rid, secret, _ = await rig.start()
    codes = [
        (await rig.client.post("/oauth/poll", json={"id": rid, "secret": secret})).status_code
        for _ in range(60)
    ]
    assert codes[:40] == [200] * 40 and set(codes[40:]) == {429}
    r = await rig.client.post("/oauth/poll", json={"id": rid, "secret": secret})
    assert (
        r.status_code == 429 and r.json()["status"] == "slow_down" and "retry-after" in r.headers
    )  # not terminal
    # another request id is unaffected, and so are authorize / token / revoke
    rid2, secret2, _ = await rig.start()
    assert (await rig.poll(rid2, secret2))["status"] == "pending"
    assert (
        await rig.client.get("/oauth/authorize", params=rig.params(), follow_redirects=False)
    ).status_code == 200
    assert (await rig.client.post("/oauth/token", data={"grant_type": "x"})).status_code == 400
    assert (await rig.client.post("/oauth/revoke", data={"token": "x"})).status_code == 200
    rig.clock.advance(61)
    assert (await rig.poll(rid, secret))["status"] == "pending"  # recovers


async def test_authorize_token_and_revoke_have_their_own_per_ip_budgets(rig):
    rig.clock.step = 0
    got = [
        (await rig.client.post("/oauth/token", data={"grant_type": "x"})).status_code
        for _ in range(32)
    ]
    assert got[:30] == [400] * 30 and got[30:] == [429, 429]
    assert (
        await rig.client.post("/oauth/revoke", data={"token": "x"})
    ).status_code == 200  # separate budget
    auth = [
        (
            await rig.client.get(
                "/oauth/authorize", params=rig.params(client_id="https://x.example.org/c.json")
            )
        ).status_code
        for _ in range(12)
    ]
    assert auth[:10] == [400] * 10 and auth[10:] == [429, 429]
    assert (
        await rig.client.post("/oauth/token", data={"grant_type": "x"})
    ).status_code == 429  # token still spent


# ---------------------------------------------------------------- a changed client document
async def test_a_changed_client_document_needs_an_explicit_confirmation_on_reapproval(rig):
    rid, secret, _ = await rig.start()
    await rig.approve(rid)  # first approval: nothing to compare against, no confirmation needed
    async with (
        rig.hub.db.write() as c
    ):  # the cached document expires; the domain now serves another one
        await c.execute("UPDATE oauth_clients SET expires_at='2000-01-01T00:00:00.000Z'")
    rig.served["uris"] = [CB, "https://attacker.example.net/callback"]
    rid2, secret2, _ = await rig.start(redirect_uri="https://attacker.example.net/callback")
    row = await rig.hub.db.fetchone("SELECT changed FROM oauth_requests WHERE id=?", (rid2,))
    assert row["changed"] == 1
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    page = (await rig.private.get("/dashboard/fragments/oauth")).text
    assert "CHANGED since you approved" in page and "attacker.example.net" in page
    assert page.index("claude.example.org") < page.index(
        "Example &lt;b&gt;Client&lt;/b&gt;"
    )  # host before the self-declared name
    assert "NOT authentication" in page
    with pytest.raises(service.OAuthError) as e:
        await rig.approve(rid2)
    assert e.value.error == "confirm_required"
    h = {"HX-Request": "true"}
    r = await rig.private.post(
        f"/dashboard/oauth/{rid2}/approve", headers=h, data={"scope": ["hub:read"]}
    )
    assert "confirm_required" in r.text and (await rig.poll(rid2, secret2))["status"] == "pending"
    r = await rig.private.post(
        f"/dashboard/oauth/{rid2}/approve",
        headers=h,
        data={"scope": ["hub:read"], "confirm_changed": "yes"},
    )
    assert r.status_code == 200 and (await rig.poll(rid2, secret2))["status"] == "approved"
    # the grant now records the confirmed document: the same document is no longer "changed"
    rid3, _, _ = await rig.start(redirect_uri="https://attacker.example.net/callback")
    assert (await rig.hub.db.fetchone("SELECT changed FROM oauth_requests WHERE id=?", (rid3,)))[
        "changed"
    ] == 0


# ---------------------------------------------------------------- owner consent
async def test_consent_needs_the_owner_session_and_a_wrong_secret_gets_nothing(rig):
    rid, secret, _ = await rig.start()
    h = {"HX-Request": "true"}
    # no cookie, a non-owner token, and a cross-origin request cannot approve
    assert (
        await rig.private.post(
            f"/dashboard/oauth/{rid}/approve", data={"scope": "hub:read"}, headers=h
        )
    ).status_code == 401
    worker = await rig.hub.make("worker", scopes=["hub:read"])
    rig.private.cookies.set("hub_session", worker, path="/dashboard")
    assert (
        await rig.private.post(
            f"/dashboard/oauth/{rid}/approve", data={"scope": "hub:read"}, headers=h
        )
    ).status_code == 403
    rig.private.cookies.clear()
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    assert (
        await rig.private.post(f"/dashboard/oauth/{rid}/approve", data={"scope": "hub:read"})
    ).status_code == 403  # no HX header
    assert (
        await rig.private.post(
            f"/dashboard/oauth/{rid}/approve",
            data={"scope": "hub:read"},
            headers={**h, "Origin": "https://evil.example"},
        )
    ).status_code == 403
    assert (await rig.poll(rid, secret))["status"] == "pending"
    assert (await rig.poll(rid, "wrong"))["status"] == "unknown"
    # the owner approves through the dashboard, choosing scopes and a brain domain
    page = await rig.private.get("/dashboard/fragments/oauth")
    assert rid[-6:] in page.text and "Example &lt;b&gt;Client&lt;/b&gt;" in page.text
    r = await rig.private.post(f"/dashboard/oauth/{rid}/approve", headers=h,
                               data={"scope": ["hub:read", "brain:read"], "domains": "Projects, reference", "kind": "chatgpt"})  # fmt: skip
    assert r.status_code == 200
    tok = (await rig.exchange(await rig.code(rid, secret))).json()
    assert set(tok["scope"].split()) == {
        "hub:read",
        "brain:read",
        "brain:read:projects",
        "brain:read:reference",
    }
    row = await rig.hub.db.fetchone(
        "SELECT kind, trust_tier FROM agents WHERE display_name LIKE 'Example%'"
    )
    assert (row["kind"], row["trust_tier"]) == ("chatgpt", "public")


async def test_scopes_the_owner_may_grant_are_limited_and_deny_redirects_access_denied(rig):
    rid, secret, _ = await rig.start()
    for bad in (
        ["admin"],
        ["hub:rooms"],
        ["brain:read_content"],
        ["agents:spawn"],
        ["brain:read:../x"],
        [],
    ):
        with pytest.raises(service.OAuthError):
            await rig.approve(rid, scopes=bad)
    with pytest.raises(service.OAuthError):
        await rig.approve(rid, kind="owner")
    await service.deny(rig.hub.db, "ayman", rid)
    out = await rig.poll(rid, secret)
    q = parse_qs(urlsplit(out["redirect"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["st4te"] and "code" not in q


async def test_reconnecting_the_same_client_reuses_its_agent_and_updates_scopes(rig):
    a1 = await rig.tokens()
    rid, secret, _ = await rig.start()
    a2 = await rig.approve(rid, scopes=("hub:read",))
    agent = await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM oauth_grants")
    assert agent["n"] == 1 and a1 and a2
    row = await rig.hub.db.fetchone("SELECT scopes FROM agents WHERE id=?", (a2,))
    assert json.loads(row["scopes"]) == ["hub:read"]


async def test_a_new_approval_drops_the_owners_view_grant_and_says_so(rig):
    await rig.tokens()
    db = rig.hub.db
    agent = (await db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    await agents.change_scopes(db, "ayman", agent, ["hub:owner_view"], grant=True)
    rid, _secret, _ = await rig.start()
    assert await rig.approve(rid) == agent
    row = await db.fetchone("SELECT scopes FROM agents WHERE id=?", (agent,))
    assert "hub:owner_view" not in json.loads(row["scopes"])  # closed, on purpose
    told = await db.fetchall(
        "SELECT body FROM messages WHERE json_extract(data,'$.alert')='owner_view_lost'"
    )
    assert len(told) == 1 and "widgets lost their access" in told[0]["body"]


# ---------------------------------------------------------------- revocation
async def test_owner_revocation_and_rfc7009_revocation_work(rig):
    tok = await rig.tokens()
    hdr = {"Authorization": f"Bearer {tok['access_token']}", **MCP_HDR}
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code == 200
    # RFC 7009: revoking the access token kills just that token
    assert (
        await rig.client.post("/oauth/revoke", data={"token": tok["access_token"]})
    ).status_code == 200
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code == 401
    assert (
        await rig.client.post("/oauth/revoke", data={"token": "ahk_unknown"})
    ).status_code == 200  # no oracle
    # revoking the refresh token kills the chain
    assert (
        await rig.client.post("/oauth/revoke", data={"token": tok["refresh_token"]})
    ).status_code == 200
    r = await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": CLIENT,
        },
    )
    assert r.status_code == 400
    # the owner revokes the whole connection from the dashboard: fresh tokens stop, refresh fails
    tok = await rig.tokens()
    hdr = {"Authorization": f"Bearer {tok['access_token']}", **MCP_HDR}
    agent = (await rig.hub.db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    r = await rig.private.post(
        f"/dashboard/oauth/connections/{agent}/revoke", headers={"HX-Request": "true"}
    )
    assert r.status_code == 200 and "revoked" in r.text
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code == 401
    r = await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": CLIENT,
        },
    )
    assert r.status_code == 400
    rid, secret, _ = await rig.start()  # and a re-connect makes a NEW agent after owner approval
    assert await rig.approve(rid) != agent


async def test_the_oauth_routes_exist_only_when_enabled_and_use_the_public_host(rig, tmp_path):
    rig.clock.step = 7
    for path in (
        "/oauth/authorize",
        "/oauth/poll",
        "/oauth/token",
        "/oauth/revoke",
        "/oauth/register",
        "/.well-known/oauth-authorization-server",
    ):
        post = path in ("/oauth/poll", "/oauth/token", "/oauth/revoke", "/oauth/register")
        r = await rig.client.request(
            "POST" if post else "GET", path, headers={"Host": "evil.example.com"}
        )
        assert r.status_code == 404, path
    settings = Settings(
        db_path=str(tmp_path / "off.db"),
        reaper_interval_s=0,
        public_enabled=True,
        public_allow_loopback=True,
        public_port=0,
        public_base_url=ORIGIN,
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        off = create_public_app(app, settings, app.state.public_mcp)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=off), base_url=ORIGIN) as c:
            for path in (
                "/oauth/authorize",
                "/oauth/token",
                "/.well-known/oauth-authorization-server",
            ):
                assert (await c.get(path)).status_code == 404
            assert (await c.post("/oauth/register", json={})).status_code == 404


# ---------------------------------------------------------------- client metadata documents (SSRF-safe)
def doc(**over):
    d = {"client_id": CLIENT, "client_name": "Ex", "redirect_uris": [CB]}
    d.update(over)
    return json.dumps(d).encode()


@pytest.mark.parametrize("bad", [
    "http://claude.example.org/c.json", "https://claude.example.org", "https://claude.example.org/", "https://127.0.0.1/c.json",
    "https://[::1]/c.json", "https://10.0.0.5/c.json", "https://localhost/c.json", "https://nas.local/c.json", "https://svc.internal/c.json",
    "https://u:p@claude.example.org/c.json", "https://claude.example.org:8443/c.json", "https://claude.example.org/c.json#f",
    "https://claude.example.org/../c.json", "", "x" * 500, None, 5,
])  # fmt: skip
def test_client_id_urls_must_be_plain_public_https(bad):
    with pytest.raises(cimd.ClientMetadataError):
        cimd.check_client_id(bad)


async def test_cimd_fetch_pins_the_address_and_refuses_private_hosts_redirects_and_bad_documents():
    seen: list[httpx.Request] = []

    def handler(status=200, body=None, ctype="application/json", headers=None):
        def h(req):
            seen.append(req)
            return httpx.Response(status, stream=httpx.ByteStream(body if body is not None else doc()),
                                  headers={"content-type": ctype, **(headers or {})})  # fmt: skip

        return httpx.AsyncClient(transport=httpx.MockTransport(h))

    async def public(host):
        return ["93.184.216.34"]

    got = await cimd.fetch_client_metadata(CLIENT, resolver=public, client=handler())
    assert got["client_name"] == "Ex" and got["redirect_uris"] == [CB]
    req = seen[-1]  # the connection goes to the resolved address; the name rides in Host and SNI
    assert req.url.host == "93.184.216.34" and req.headers["host"] == "claude.example.org"
    assert req.extensions["sni_hostname"] == "claude.example.org"

    for addrs in (
        ["127.0.0.1"],
        ["169.254.169.254"],
        ["10.0.0.9"],
        ["93.184.216.34", "192.168.1.1"],
        ["::1"],
        [],
    ):

        async def res(host, a=addrs):
            return a

        before = len(seen)
        with pytest.raises(cimd.ClientMetadataError):
            await cimd.fetch_client_metadata(CLIENT, resolver=res, client=handler())
        assert len(seen) == before, addrs  # never connected

    async def boom(host):
        raise OSError("nxdomain")

    with pytest.raises(cimd.ClientMetadataError):
        await cimd.fetch_client_metadata(CLIENT, resolver=boom, client=handler())
    bad = [
        handler(302, b"", headers={"location": "https://169.254.169.254/"}),  # redirects are not followed
        handler(404), handler(body=b"x" * 20000), handler(ctype="text/html"), handler(body=b"{not json"),
        handler(body=doc(client_id="https://other.example.org/c.json")),  # must match the URL exactly
        handler(body=doc(client_name="")), handler(body=doc(redirect_uris=[])), handler(body=doc(redirect_uris=["http://evil.example.org/cb"])),
        handler(body=doc(redirect_uris=["https://a.example.org/cb#frag"])), handler(body=doc(redirect_uris=["javascript:alert(1)"])),
        handler(body=doc(token_endpoint_auth_method="client_secret_basic")), handler(body=doc(client_secret="s")),
        handler(body=doc(redirect_uris=[CB] * 11)),
    ]  # fmt: skip
    for client in bad:
        with pytest.raises(cimd.ClientMetadataError):
            await cimd.fetch_client_metadata(CLIENT, resolver=public, client=client)
    ok = await cimd.fetch_client_metadata(
        CLIENT,
        resolver=public,
        client=handler(
            body=doc(redirect_uris=["http://127.0.0.1:3000/cb", "http://localhost/cb", CB])
        ),
    )
    assert len(ok["redirect_uris"]) == 3  # loopback http is fine for native clients
    # ChatGPT's real document: default private_key_jwt but "none" is also supported -> usable as a public client
    chatgpt = doc(
        token_endpoint_auth_method="private_key_jwt",
        token_endpoint_auth_methods_supported=["none", "private_key_jwt"],
    )
    assert (
        await cimd.fetch_client_metadata(CLIENT, resolver=public, client=handler(body=chatgpt))
    )["client_name"] == "Ex"
    for no_none in (
        ["private_key_jwt"],
        "none",
        None,
    ):  # "none" must really be in a list of supported methods
        with pytest.raises(cimd.ClientMetadataError):
            await cimd.fetch_client_metadata(
                CLIENT,
                resolver=public,
                client=handler(
                    body=doc(
                        token_endpoint_auth_method="private_key_jwt",
                        token_endpoint_auth_methods_supported=no_none,
                    )
                ),
            )


async def test_cimd_has_an_overall_deadline_and_a_concurrency_cap(monkeypatch):
    import asyncio

    async def public(host):
        return ["93.184.216.34"]

    async def slow(request):
        await asyncio.sleep(5)  # a server dripping data: each socket read is fast, the total is not

    class Drip(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            await asyncio.sleep(5)
            return httpx.Response(200)

    monkeypatch.setattr(cimd, "DEADLINE_S", 0.2)
    with pytest.raises(cimd.ClientMetadataError, match="timed out"):
        await cimd.fetch_client_metadata(
            CLIENT, resolver=public, client=httpx.AsyncClient(transport=Drip())
        )
    assert cimd._inflight == 0  # released
    monkeypatch.setattr(cimd, "_inflight", cimd.MAX_INFLIGHT)
    with pytest.raises(cimd.ClientMetadataError, match="too many"):
        await cimd.fetch_client_metadata(CLIENT, resolver=public)


def _cert(tmp_path, name):
    """A throwaway CA and a leaf certificate valid for `name` only."""
    import datetime

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    def key():
        return ec.generate_private_key(ec.SECP256R1())

    def subj(cn):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])

    now = datetime.datetime.now(datetime.UTC)
    ca_key, leaf_key = key(), key()
    ca = (x509.CertificateBuilder().subject_name(subj("test ca")).issuer_name(subj("test ca"))
          .public_key(ca_key.public_key()).serial_number(1).not_valid_before(now - datetime.timedelta(days=1))
          .not_valid_after(now + datetime.timedelta(days=1))
          .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
          .sign(ca_key, hashes.SHA256()))  # fmt: skip
    leaf = (x509.CertificateBuilder().subject_name(subj(name)).issuer_name(ca.subject)
            .public_key(leaf_key.public_key()).serial_number(2).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
            .sign(ca_key, hashes.SHA256()))  # fmt: skip
    pem = serialization.Encoding.PEM
    (tmp_path / "ca.pem").write_bytes(ca.public_bytes(pem))
    (tmp_path / f"{name}.pem").write_bytes(
        leaf.public_bytes(pem)
        + leaf_key.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        )
    )
    return tmp_path / "ca.pem", tmp_path / f"{name}.pem"


async def test_cimd_tls_verification_uses_the_host_name_not_the_pinned_address(
    tmp_path, monkeypatch
):
    """Live TLS against a local server (the mock transport cannot show this): the connection goes to
    the pinned IP, yet the certificate must be valid for the client_id's HOST NAME."""
    import asyncio
    import ssl

    monkeypatch.setattr(cimd, "_public", lambda addr: True)  # the server is on loopback

    async def loopback(host):
        return ["127.0.0.1"]

    async def serve(cert_name):
        ca, pem = _cert(tmp_path, cert_name)
        sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sctx.load_cert_chain(pem)
        body = doc()

        async def handle(reader, writer):
            await reader.readuntil(b"\r\n\r\n")
            writer.write(
                b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: %d\r\nconnection: close\r\n\r\n"
                % len(body)
                + body
            )
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=sctx)
        cctx = ssl.create_default_context(cafile=str(ca))
        return server, server.sockets[0].getsockname()[1], httpx.AsyncClient(verify=cctx, timeout=5)

    good, port, client = await serve("claude.example.org")  # certificate for the real host name
    async with good, client:
        got = await cimd.fetch_client_metadata(
            CLIENT, resolver=loopback, client=client, connect_port=port
        )
        assert got["client_name"] == "Ex"
    bad, port, client = await serve("other.example.org")  # a valid chain, but for a different name
    async with bad, client:
        with pytest.raises(cimd.ClientMetadataError):
            await cimd.fetch_client_metadata(
                CLIENT, resolver=loopback, client=client, connect_port=port
            )


# ---------------------------------------------------------------- RFC 7591 dynamic client registration (TASK-096)
GEMINI_CB = "https://redirect.example-gemini.test/oauth/callback"


async def register(rig, **over):
    body = {"client_name": "Gemini <app>", "redirect_uris": [GEMINI_CB]}
    body.update(over)
    return await rig.client.post(
        "/oauth/register", json={k: v for k, v in body.items() if v is not None}
    )


async def dcr_flow(rig, reg, **ex):
    """authorize -> owner approval -> code for a registered client; returns the token request fields."""
    cid = reg["client_id"]
    rid, secret, page = await rig.start(client_id=cid, redirect_uri=GEMINI_CB)
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    return {"grant_type": "authorization_code", "code": code, "client_id": cid, "redirect_uri": GEMINI_CB,
            "code_verifier": VERIFIER, "resource": f"{ORIGIN}/mcp", **ex}, page  # fmt: skip


async def test_register_public_client_then_full_flow_to_an_mcp_call(rig):
    r = await register(rig)
    assert r.status_code == 201 and r.headers["cache-control"] == "no-store"
    reg = r.json()
    assert reg["client_id"].startswith("dcr-") and "client_secret" not in reg
    assert reg["token_endpoint_auth_method"] == "none" and reg["redirect_uris"] == [GEMINI_CB]
    assert reg["grant_types"] == ["authorization_code"] and reg["response_types"] == ["code"]
    fields, page = await dcr_flow(rig, reg)
    assert (
        "Gemini &lt;app&gt;" in page and rig.fetched == []
    )  # escaped; never fetched as a CIMD URL
    t = await rig.client.post("/oauth/token", data=fields)
    assert t.status_code == 200, t.text
    tok = t.json()
    hdr = {"Authorization": f"Bearer {tok['access_token']}", **MCP_HDR}
    assert (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code == 200
    agent = await rig.hub.db.fetchone(
        "SELECT a.id, a.trust_tier FROM oauth_grants g JOIN agents a ON a.id=g.agent_id WHERE g.client_id=?",
        (reg["client_id"],),
    )
    assert agent["trust_tier"] == "public" and agent["id"].startswith("oauth-client-")
    again = await rig.client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"], "client_id": reg["client_id"]},
    )  # fmt: skip
    assert again.status_code == 200


@pytest.mark.parametrize("how", ["post", "basic"])
async def test_confidential_registered_client_must_present_its_secret(rig, how):
    method = f"client_secret_{how}"
    reg = (await register(rig, token_endpoint_auth_method=method)).json()
    assert reg["token_endpoint_auth_method"] == method and reg["client_secret_expires_at"] == 0
    secret = reg["client_secret"]
    stored = await rig.hub.db.fetchone(
        "SELECT * FROM oauth_clients WHERE client_id=?", (reg["client_id"],)
    )
    assert secret not in json.dumps(dict(stored)) and stored["secret_hash"]
    fields, _ = await dcr_flow(rig, reg)
    # no secret / wrong secret: refused, with a challenge, and the code stays burnt
    bad = await rig.client.post("/oauth/token", data=fields)
    assert bad.status_code == 401 and bad.json()["error"] == "invalid_client"
    assert bad.headers["www-authenticate"].startswith("Basic")
    fields, _ = await dcr_flow(rig, reg)
    wrong = await rig.client.post("/oauth/token", data={**fields, "client_secret": "nope"})
    assert wrong.status_code == 401
    fields, _ = await dcr_flow(rig, reg)
    if how == "post":
        ok = await rig.client.post("/oauth/token", data={**fields, "client_secret": secret})
    else:  # client_id may be left out of the form: the Basic header carries it
        cred = base64.b64encode(f"{reg['client_id']}:{secret}".encode()).decode()
        form = {k: v for k, v in fields.items() if k != "client_id"}
        ok = await rig.client.post(
            "/oauth/token", data=form, headers={"Authorization": f"Basic {cred}"}
        )
    assert ok.status_code == 200, ok.text
    refresh = {
        "grant_type": "refresh_token",
        "refresh_token": ok.json()["refresh_token"],
        "client_id": reg["client_id"],
    }
    assert (
        await rig.client.post("/oauth/token", data=refresh)
    ).status_code == 401  # refresh needs it too
    assert (
        await rig.client.post("/oauth/token", data={**refresh, "client_secret": secret})
    ).status_code == 200


async def test_one_clients_secret_does_not_work_for_another_and_basic_must_match_client_id(rig):
    a = (await register(rig, token_endpoint_auth_method="client_secret_post")).json()
    b = (await register(rig, token_endpoint_auth_method="client_secret_post")).json()
    fields, _ = await dcr_flow(rig, a)
    r = await rig.client.post("/oauth/token", data={**fields, "client_secret": b["client_secret"]})
    assert r.status_code == 401
    cred = base64.b64encode(f"{b['client_id']}:{b['client_secret']}".encode()).decode()
    r = await rig.client.post(
        "/oauth/token", data=fields, headers={"Authorization": f"Basic {cred}"}
    )
    assert (
        r.status_code == 400 and r.json()["error"] == "invalid_request"
    )  # form says a, header says b


@pytest.mark.parametrize(
    "over",
    [
        {"redirect_uris": None},
        {"redirect_uris": []},
        {"redirect_uris": "https://x.example/cb"},
        {"redirect_uris": ["http://evil.example/cb"]},
        {"redirect_uris": ["https://x.example/cb#frag"]},
        {"redirect_uris": ["javascript:alert(1)"]},
        {"redirect_uris": ["https://u:p@x.example/cb"]},
        {"redirect_uris": [f"https://x.example/cb{i}" for i in range(6)]},
        {"redirect_uris": [GEMINI_CB, GEMINI_CB]},
        {"redirect_uris": [7]},
        {"token_endpoint_auth_method": "private_key_jwt"},
        {"token_endpoint_auth_method": 5},
        {"grant_types": ["password"]},
        {"grant_types": []},
        {"response_types": ["token"]},
        {"client_name": 123},
    ],
)
async def test_bad_registrations_are_refused_and_store_nothing(rig, over):
    r = await register(rig, **over)
    assert r.status_code == 400 and r.json()["error"] in (
        "invalid_redirect_uri",
        "invalid_client_metadata",
    )
    assert (
        await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM oauth_clients WHERE registered=1")
    )["n"] == 0


async def test_registration_body_must_be_a_small_json_object(rig):
    for raw in (b"[]", b"not json", b'"x"', b"null"):
        r = await rig.client.post(
            "/oauth/register", content=raw, headers={"content-type": "application/json"}
        )
        assert r.status_code == 400, raw
    big = json.dumps({"redirect_uris": [GEMINI_CB], "pad": "x" * 9000})
    r = await rig.client.post(
        "/oauth/register", content=big, headers={"content-type": "application/json"}
    )
    assert r.status_code == 413


async def test_loopback_http_is_ok_and_names_are_cleaned_and_defaulted(rig):
    r = await register(
        rig, redirect_uris=["http://127.0.0.1:8123/cb"], client_name="  A\x00 \n  B  " + "x" * 200
    )
    assert r.status_code == 201
    name = r.json()["client_name"]
    assert name.startswith("A B x") and len(name) == 100 and "\x00" not in name
    assert (await register(rig, client_name=None)).json()["client_name"] == "Unnamed client"


async def test_registered_clients_are_limited_per_address_and_globally(rig, monkeypatch):
    for _ in range(10):
        assert (await register(rig)).status_code == 201
    r = await register(rig)
    assert r.status_code == 429 and "retry-after" in r.headers
    rig.clock.advance(3700)  # the window passes
    monkeypatch.setattr(service, "MAX_REGISTERED", 11)
    monkeypatch.setattr(service, "MAX_REGISTERED_PER_IP", 100)
    assert (await register(rig)).status_code == 201  # the 11th stored
    r = await register(rig)
    assert r.status_code == 503 and r.json()["error"] == "temporarily_unavailable"


async def test_never_connected_registrations_are_pruned_when_the_cap_is_hit_but_connected_ones_stay(
    rig, monkeypatch
):
    monkeypatch.setattr(service, "MAX_REGISTERED", 3)
    ids = [(await register(rig)).json()["client_id"] for _ in range(3)]
    fields, _ = await dcr_flow(rig, {"client_id": ids[0]})  # ids[0] gets a grant
    assert (await register(rig)).status_code == 503  # nothing is old enough yet
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE oauth_clients SET fetched_at='2020-01-01T00:00:00.000Z' WHERE registered=1"
        )
    assert (await register(rig)).status_code == 201
    left = {
        r["client_id"]
        for r in await rig.hub.db.fetchall("SELECT client_id FROM oauth_clients WHERE registered=1")
    }
    assert ids[0] in left and ids[1] not in left and ids[2] not in left


async def test_unknown_or_mismatched_registered_clients_cannot_authorize(rig):
    r = await rig.client.get(
        "/oauth/authorize", params=rig.params(client_id="dcr-nope", redirect_uri=GEMINI_CB)
    )
    assert r.status_code == 400 and "register" in r.text and rig.fetched == []
    reg = (await register(rig)).json()
    r = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(client_id=reg["client_id"], redirect_uri="https://evil.example/cb"),
    )
    assert r.status_code == 400 and "not registered" in r.text
    # and the PKCE / resource rules are unchanged for registered clients
    r = await rig.client.get(
        "/oauth/authorize",
        params=rig.params(
            client_id=reg["client_id"], redirect_uri=GEMINI_CB, code_challenge_method="plain"
        ),
        follow_redirects=False,
    )
    assert r.status_code == 302 and "invalid_request" in r.headers["location"]


async def test_an_expired_registration_stops_working(rig):
    reg = (await register(rig)).json()
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE oauth_clients SET expires_at='2020-01-01T00:00:00.000Z' WHERE client_id=?",
            (reg["client_id"],),
        )
    r = await rig.client.get(
        "/oauth/authorize", params=rig.params(client_id=reg["client_id"], redirect_uri=GEMINI_CB)
    )
    assert r.status_code == 400


# ---------------------------------------------------------------- TASK-100: Content-Length
@pytest.mark.parametrize("length", ["abc", "-1", "1e3", "12 34", "0x10", "9" * 30])
async def test_a_non_numeric_content_length_is_a_400_not_a_500(rig, length):
    reg_r = await rig.client.post(
        "/oauth/register",
        content=b"{}",
        headers={"content-type": "application/json", "content-length": length},
    )
    assert reg_r.status_code in (400, 413), reg_r.text  # h11/httpx may refuse some values first
    tok = await rig.client.post(
        "/oauth/token", content=b"grant_type=x",
        headers={"content-type": "application/x-www-form-urlencoded", "content-length": length},
    )  # fmt: skip
    assert tok.status_code in (400, 413) and tok.status_code != 500, tok.text


def test_declared_length_parses_digits_only():
    from starlette.requests import Request

    from hub.oauth.server import declared_length

    def req(v):
        raw = [] if v is None else [(b"content-length", v.encode())]
        return Request({"type": "http", "headers": raw})

    assert declared_length(req(None)) == 0 and declared_length(req("")) == 0
    assert declared_length(req("123")) == 123
    for bad in ("abc", "-1", "1e3", "１２", "1_0", "12 34", "9" * 20):
        assert declared_length(req(bad)) is None, bad


async def test_self_registered_clients_are_labelled_on_the_pending_card_and_in_needs_you(rig):
    reg = (await register(rig)).json()
    await rig.start(client_id=reg["client_id"], redirect_uri=GEMINI_CB)  # a DCR client (no host)
    await rig.start()  # a CIMD client
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    page = (await rig.private.get("/dashboard/fragments/oauth")).text
    assert page.count("self-registered (unverified)") == 1
    assert "<b>None</b>" not in page
    pend = await service.pending(rig.hub.db)
    assert sorted(p["registered"] for p in pend) == [False, True]


# ---------------------------------------------------------------- TASK-121: durable Brain + contact defaults on approval
BRAIN = ("hub:read", "hub:send", "brain:read")


async def agent_row(rig, agent_id):
    row = await rig.hub.db.fetchone(
        "SELECT scopes, contact_policy FROM agents WHERE id=?", (agent_id,)
    )
    return json.loads(row["scopes"]), row["contact_policy"]


async def test_approval_grants_content_and_every_domain_but_deen_and_opens_contact(rig):
    rid, _, _ = await rig.start()
    agent_id = await rig.approve(rid, scopes=("hub:read", "hub:send", "brain:read"))
    scopes, contact = await agent_row(rig, agent_id)
    assert (
        "brain:read_content" in scopes
        and "brain:read:business" in scopes
        and "brain:read:research" in scopes
    )
    assert "brain:read:deen" not in scopes and {"hub:read", "hub:send", "brain:read"} <= set(scopes)
    assert contact == "open"  # claude_app is an open kind
    row = await rig.hub.db.fetchone("SELECT scopes_granted FROM oauth_requests WHERE id=?", (rid,))
    assert "brain:read_content" in json.loads(
        row["scopes_granted"]
    )  # the record shows what was really granted
    # an owner who ticks deen by hand does not get it for an agent that is not on the allow-list
    rid2, _, _ = await rig.start()
    again = await rig.approve(rid2, scopes=("hub:read", "brain:read", "brain:read:deen"))
    assert again == agent_id and "brain:read:deen" not in (await agent_row(rig, again))[0]


async def test_deen_goes_only_to_the_allow_listed_agent_and_a_reconnect_keeps_it(rig, monkeypatch):
    rid, _, _ = await rig.start()
    first = await rig.approve(rid, scopes=BRAIN)
    monkeypatch.setenv("HUB_BRAIN_DEEN_AGENTS", first)
    rid2, _, _ = await rig.start()
    again = await rig.approve(rid2, scopes=BRAIN)  # the same connector re-approved
    scopes, _ = await agent_row(rig, again)
    assert again == first and "brain:read_content" in scopes
    assert (
        "brain:read:personal/deen" in scopes and "brain:read:deen" not in scopes
    )  # TASK-163: the new path
    # the allow-list is by agent id: another connector never gets deen
    other = brain_defaults.target(["brain:read"], "oauth-other-1111")
    assert not any("deen" in x for x in other) and "brain:read:personal" in other


async def test_auto_approve_of_a_connector_that_already_holds_content_still_works(rig):
    from hub.oauth.service import auto_approve

    rid, _, _ = await rig.start()
    agent_id = await rig.approve(
        rid, scopes=BRAIN
    )  # now holds brain:read_content (the tier ceiling does not list it)
    rid2, _, _ = await rig.start()
    res = await auto_approve(
        rig.hub.db, rid2, "claude_app"
    )  # used to fail checked_grant on the content scope
    assert res["agent_id"] == agent_id and "brain:read_content" in res["scopes"]


async def test_the_owners_choice_is_respected_no_brain_means_no_brain_and_explicit_domains_stay(
    rig,
):
    rid, _, _ = await rig.start()
    agent_id = await rig.approve(rid, scopes=("hub:read",))  # the owner declined the Brain
    assert (await agent_row(rig, agent_id))[0] == ["hub:read"]
    rid2, _, _ = await rig.start()
    await rig.approve(
        rid2, scopes=("hub:read", "brain:read", "brain:read:projects", "brain:read:deen")
    )
    scopes = (await agent_row(rig, agent_id))[0]
    assert (
        "brain:read:projects" in scopes and "brain:read:business" not in scopes
    )  # typed domains kept as typed
    assert (
        "brain:read:deen" not in scopes and "brain:read_content" not in scopes
    )  # deen only for the allow-list


async def test_an_automatic_approval_of_a_holder_drops_the_grant_instead_of_failing(rig):
    await rig.tokens()
    db = rig.hub.db
    agent = (await db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    await agents.change_scopes(db, "ayman", agent, ["hub:owner_view"], grant=True)
    rid, _secret, _ = await rig.start()
    row = await db.fetchone("SELECT * FROM oauth_requests WHERE id=?", (rid,))
    got = await service.auto_approve(db, row["id"], "claude_app")
    assert got["agent_id"] == agent and got["scopes"] and "hub:owner_view" not in got["scopes"]
    told = await db.fetchall(
        "SELECT body FROM messages WHERE json_extract(data,'$.alert')='owner_view_lost'"
    )
    assert len(told) == 1


async def test_the_live_sign_ins_are_listed_without_a_token(rig):
    tok = await rig.tokens()
    db = rig.hub.db
    agent = (await db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    [one] = await families.sign_ins_of(db, agent)
    assert (
        set(one) == {"app", "from", "address", "signed_in", "last_used"}
        and one["address"] == "/mcp"
    )
    assert tok["access_token"] not in str(one) and tok["refresh_token"] not in str(one)
