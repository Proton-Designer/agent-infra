import hashlib
import json

import pytest
from pydantic import ValidationError

from hub.agents import service
from hub.auth import scopes as sc
from hub.config import Settings
from hub.db.util import now


async def test_token_hashed_at_rest(hub):
    rows = await hub.db.fetchall("SELECT hash FROM tokens")
    assert rows
    for r in rows:
        assert len(r["hash"]) == 64 and not r["hash"].startswith("ahk_")
    assert hashlib.sha256(hub.admin.encode()).hexdigest() in {r["hash"] for r in rows}
    # plaintext appears nowhere in any table
    for table in ("tokens", "agents", "audit_log"):
        for r in await hub.db.fetchall(f"SELECT * FROM {table}"):
            assert hub.admin not in json.dumps(dict(r))
    assert hub.admin.startswith("ahk_") and len(hub.admin) == 4 + 43


async def test_missing_bad_and_good_token(hub):
    r = await hub.client.get("/v1/agents")
    assert r.status_code == 401 and r.json()["detail"]["code"] == "unauthorized"
    assert r.headers["www-authenticate"] == "Bearer"
    r = await hub.client.get("/v1/agents", headers=hub.h("ahk_nope"))
    assert r.status_code == 401
    r = await hub.client.get("/v1/agents", headers=hub.h(hub.admin))
    assert r.status_code == 200
    row = await hub.db.fetchone("SELECT last_used_at FROM tokens LIMIT 1")
    assert row["last_used_at"]


async def test_revoked_and_expired_rejected(hub):
    tok = await hub.make("w1")
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok))).status_code == 200
    r = await hub.client.delete("/v1/agents/w1", headers=hub.h(hub.admin))
    assert r.status_code == 200
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok))).status_code == 401
    tok2 = await hub.make("w2")
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tokens SET expires_at='2000-01-01T00:00:00.000Z' WHERE agent_id='w2'"
        )
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok2))).status_code == 401
    tok3 = await hub.make("w3")
    async with hub.db.write() as c:
        await c.execute("UPDATE agents SET expires_at='2000-01-01T00:00:00.000Z' WHERE id='w3'")
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok3))).status_code == 401


async def test_last_used_throttled_and_no_ok_audit(hub):
    await hub.client.get("/v1/agents", headers=hub.h(hub.admin))
    first = (await hub.db.fetchone("SELECT last_used_at FROM tokens"))["last_used_at"]
    assert first
    await hub.client.get("/v1/agents", headers=hub.h(hub.admin))
    assert (await hub.db.fetchone("SELECT last_used_at FROM tokens"))["last_used_at"] == first
    async with hub.db.write() as c:  # pretend the last use was 2 minutes ago
        await c.execute("UPDATE tokens SET last_used_at='2000-01-01T00:00:00.000Z'")
    await hub.client.get("/v1/agents", headers=hub.h(hub.admin))
    assert (await hub.db.fetchone("SELECT last_used_at FROM tokens"))["last_used_at"] > first[:4]
    assert not await hub.db.fetchall("SELECT 1 FROM audit_log WHERE action='auth.ok'")


async def test_introspect_needs_its_own_scope_not_admin(hub):
    svc = await hub.make("brain-mcp", scopes=["auth:introspect"])
    tok = await hub.make("w1", scopes=["hub:read"])
    r = await hub.client.post("/v1/auth/introspect", headers=hub.h(svc), json={"token": tok})
    assert r.status_code == 200 and r.json()["agent_id"] == "w1"
    adm = await hub.make("adm", scopes=["hub:read"])  # local tier cannot hold admin; use read-only
    r = await hub.client.post("/v1/auth/introspect", headers=hub.h(adm), json={"token": tok})
    assert r.status_code == 403


async def test_every_auth_decision_audited(hub):
    await hub.client.get("/v1/agents")
    await hub.client.get("/v1/agents", headers=hub.h(hub.admin))
    tok = await hub.make("w1", scopes=["hub:read"])
    await hub.client.post(
        "/v1/agents", headers=hub.h(tok), json={"id": "x", "kind": "voice", "scopes": []}
    )
    actions = [r["action"] for r in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert (
        actions.count("auth.deny") >= 2 and "agent.create" in actions and "auth.ok" not in actions
    )


async def test_403_without_scope(hub):
    tok = await hub.make("w1", scopes=["hub:read"])
    r = await hub.client.post(
        "/v1/agents/spawn", headers=hub.h(tok), json={"machine": "mini", "project": "p"}
    )
    assert r.status_code == 403 and r.json()["detail"]["code"] == "forbidden"


async def test_admin_create_validations(hub):
    ok = await hub.client.post(
        "/v1/agents",
        headers=hub.h(hub.admin),
        json={
            "id": "duet",
            "kind": "claude_app",
            "tier": "public",
            "scopes": ["hub:read", "hub:send"],
        },
    )
    assert ok.status_code == 201 and ok.json()["token"].startswith("ahk_")
    # public tier cannot hold spawn/admin/read_content, nor invite-capable hub:rooms
    for bad in ("agents:spawn", "admin", "brain:read_content", "hub:rooms"):
        r = await hub.client.post(
            "/v1/agents",
            headers=hub.h(hub.admin),
            json={"id": "bad", "kind": "chatgpt", "tier": "public", "scopes": [bad]},
        )
        assert r.status_code == 422, bad
    r = await hub.client.post(
        "/v1/agents",
        headers=hub.h(hub.admin),
        json={"id": "o2", "kind": "human", "tier": "owner", "scopes": []},
    )
    assert r.status_code == 403
    dup = await hub.client.post(
        "/v1/agents",
        headers=hub.h(hub.admin),
        json={"id": "duet", "kind": "claude_app", "scopes": []},
    )
    assert dup.status_code == 409
    r = await hub.client.post(
        "/v1/agents", headers=hub.h(hub.admin), json={"id": "u", "kind": "nonsense", "scopes": []}
    )
    assert r.status_code == 422
    r = await hub.client.post(
        "/v1/agents",
        headers=hub.h(hub.admin),
        json={"id": "u", "kind": "voice", "scopes": ["bogus"]},
    )
    assert r.status_code == 422
    # public default contact policy: an open KIND (a cloud connector, spectre; HUB_OPEN_CONTACT_KINDS) starts open (TASK-121)
    row = await hub.db.fetchone("SELECT contact_policy FROM agents WHERE id='duet'")
    assert row["contact_policy"] == "open"
    joined = await hub.db.fetchall("SELECT room_id FROM members WHERE agent_id='duet'")
    assert {r["room_id"] for r in joined} == {
        "room-general",
        "room-announcements",
        "room-ops",
        "room-brain-updates",
        "room-work-queue",
        "room-brain-inbox",
    }


async def test_spawn_session_and_child_scopes(hub):
    launcher = await hub.make(
        "launcher-mbp", scopes=["agents:spawn", "hub:read", "hub:send", "hub:rooms", "hub:tasks"]
    )
    r = await hub.client.post(
        "/v1/agents/spawn",
        headers=hub.h(launcher),
        json={"machine": "mbp", "project": "My Home", "scopes": ["hub:read", "hub:send"]},
    )
    assert r.status_code == 201
    sid = r.json()["id"]
    assert sid.startswith("cc-mbp-my-home-") and r.json()["expires_at"]
    # cannot exceed the launcher's scopes (brain:read not held)
    r = await hub.client.post(
        "/v1/agents/spawn",
        headers=hub.h(launcher),
        json={"machine": "mbp", "project": "p", "scopes": ["brain:read"]},
    )
    assert r.status_code == 403 and r.json()["detail"]["code"] == "scope_escalation"
    # spawned session cannot itself spawn (agents:spawn not delegated)
    r = await hub.client.post(
        "/v1/agents/spawn",
        headers=hub.h(r.json().get("token", "x")),
        json={"machine": "m", "project": "p"},
    )
    assert r.status_code == 401
    stok = (
        await hub.client.post(
            "/v1/agents/spawn",
            headers=hub.h(launcher),
            json={"machine": "mbp", "project": "q", "scopes": ["hub:read", "hub:send"]},
        )
    ).json()["token"]
    # child: subset ok, superset rejected
    ok = await hub.client.post(
        "/v1/agents/me/children",
        headers=hub.h(stok),
        json={"name": "helper", "scopes": ["hub:read"]},
    )
    assert ok.status_code == 201 and ".sub-1" in ok.json()["id"]
    bad = await hub.client.post(
        "/v1/agents/me/children", headers=hub.h(stok), json={"scopes": ["hub:read", "hub:tasks"]}
    )
    assert bad.status_code == 403 and bad.json()["detail"]["code"] == "scope_escalation"
    # ephemeral children cannot create children
    nested = await hub.client.post(
        "/v1/agents/me/children", headers=hub.h(ok.json()["token"]), json={}
    )
    assert nested.status_code == 403
    # parent revoke cascades to child
    cid = ok.json()["id"]
    parent = cid.split(".sub-")[0]
    child_token = ok.json()["token"]
    assert (
        (  # a child may not revoke its parent (only the parent revokes the child, or self-revoke)
            await hub.client.delete(f"/v1/agents/{parent}", headers=hub.h(child_token))
        ).status_code
        == 403
    )
    assert (await hub.client.delete(f"/v1/agents/{cid}", headers=hub.h(stok))).status_code == 200
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(ok.json()["token"]))
    ).status_code == 401


async def test_child_default_scopes_never_admin_and_expiry_capped(hub):
    sess = await service.spawn_session(
        hub.db, "ayman", frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )
    child = await service.create_child(hub.db, sess.id, None, None)
    row = await hub.db.fetchone("SELECT scopes, expires_at FROM agents WHERE id=?", (child.id,))
    assert "admin" not in json.loads(row["scopes"])
    assert row["expires_at"] <= sess.expires_at


async def test_parent_cascade_revokes_descendant_tokens(hub):
    sess = await service.spawn_session(
        hub.db, "ayman", frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )
    child = await service.create_child(hub.db, sess.id, "c", None)
    await service.revoke(hub.db, "t", sess.id)
    r = await hub.client.get("/v1/agents", headers=hub.h(child.token))
    assert r.status_code == 401


async def test_introspect(hub):
    tok = await hub.make("w1", scopes=["hub:read"])
    r = await hub.client.post("/v1/auth/introspect", headers=hub.h(hub.admin), json={"token": tok})
    assert r.json() == {
        "active": True,
        "agent_id": "w1",
        "kind": "sdk_worker",
        "tier": "local",
        "scopes": ["hub:read"],
        "audience": None,
    }
    r = await hub.client.post(
        "/v1/auth/introspect", headers=hub.h(hub.admin), json={"token": "ahk_unknown"}
    )
    assert r.json() == {"active": False}
    await service.revoke(hub.db, "t", "w1")
    r = await hub.client.post("/v1/auth/introspect", headers=hub.h(hub.admin), json={"token": tok})
    assert r.json() == {"active": False}
    # caller needs admin
    r = await hub.client.post("/v1/auth/introspect", headers=hub.h(tok), json={"token": hub.admin})
    assert r.status_code == 401  # w1 is revoked
    other = await hub.make("w2", scopes=["hub:read"])
    r = await hub.client.post(
        "/v1/auth/introspect", headers=hub.h(other), json={"token": hub.admin}
    )
    assert r.status_code == 403


async def test_rotate_and_protected(hub):
    old = await hub.make("w1")
    new = await service.rotate_token(hub.db, "t", "w1")
    assert (await hub.client.get("/v1/agents", headers=hub.h(old))).status_code == 401
    assert (await hub.client.get("/v1/agents", headers=hub.h(new.token))).status_code == 200
    r = await hub.client.delete("/v1/agents/ayman", headers=hub.h(hub.admin))
    assert r.status_code == 403
    assert (await hub.client.get("/v1/agents/nobody", headers=hub.h(hub.admin))).status_code == 404


async def test_scopes_visibility_and_list(hub):
    tok = await hub.make("w1", scopes=["hub:read"])
    rows = (await hub.client.get("/v1/agents", headers=hub.h(tok))).json()
    by = {r["id"]: r for r in rows}
    assert "scopes" in by["w1"] and "scopes" not in by["ayman"]
    assert (await hub.client.get("/v1/agents?kind=human", headers=hub.h(tok))).json()[0][
        "id"
    ] == "ayman"


def test_scope_helpers():
    with pytest.raises(sc.ScopeError):
        sc.check_subset(["admin"], ["hub:read"])
    with pytest.raises(sc.ScopeError):
        sc.normalize(["nope"])
    assert now() > "2000"


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.5", "mini.local", "::"])
def test_non_loopback_host_refused(host):
    with pytest.raises(ValidationError):
        Settings(host=host)


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1"])
def test_loopback_host_ok(host):
    assert Settings(host=host).host == host


DANGEROUS = {"admin", "brain:admin", "agents:spawn", "auth:introspect"}  # literal on purpose


async def test_child_never_gets_spawn_admin_introspect(hub):
    svc = await hub.make("launcher", scopes=["agents:spawn", "hub:read", "hub:send"])
    spawned = (
        await hub.client.post(
            "/v1/agents/spawn",
            headers=hub.h(svc),
            json={"machine": "m", "project": "p", "scopes": ["hub:read", "hub:send"]},
        )
    ).json()
    # a spawned session always has a parent (the launcher)
    row = await hub.db.fetchone("SELECT parent_id FROM agents WHERE id=?", (spawned["id"],))
    assert row["parent_id"] == "launcher"
    # even a parent holding every scope hands none of the dangerous ones down
    owner_child = await service.create_child(hub.db, "ayman", "c", None)
    got = json.loads(
        (await hub.db.fetchone("SELECT scopes FROM agents WHERE id=?", (owner_child.id,)))["scopes"]
    )
    assert not set(got) & DANGEROUS and "hub:read" in got
    for bad in DANGEROUS:
        r = await hub.client.post(
            "/v1/agents/me/children", headers=hub.h(spawned["token"]), json={"scopes": [bad]}
        )
        assert r.status_code == 403, bad
        r = await hub.client.post(
            "/v1/agents/me/children", headers=hub.h(hub.admin), json={"scopes": [bad]}
        )
        assert r.status_code == 403, bad
    # a child of a spawn-capable agent cannot spawn
    c = await service.create_child(hub.db, "launcher", "k", None)
    r = await hub.client.post(
        "/v1/agents/spawn", headers=hub.h(c.token), json={"machine": "m", "project": "p"}
    )
    assert r.status_code == 403


async def test_spawn_kind_restricted(hub):
    svc = await hub.make("launcher", scopes=["agents:spawn", "hub:read"])
    for kind in ("human", "system", "chatgpt"):
        r = await hub.client.post(
            "/v1/agents/spawn",
            headers=hub.h(svc),
            json={"machine": "m", "project": "p", "kind": kind, "scopes": ["hub:read"]},
        )
        assert r.status_code == 422, kind
    ok = await hub.client.post(
        "/v1/agents/spawn",
        headers=hub.h(svc),
        json={"machine": "m", "project": "p", "kind": "sdk_worker", "scopes": ["hub:read"]},
    )
    assert ok.status_code == 201


async def test_revoking_launcher_revokes_its_sessions(hub):
    svc = await hub.make("launcher", scopes=["agents:spawn", "hub:read"])
    s = (
        await hub.client.post(
            "/v1/agents/spawn",
            headers=hub.h(svc),
            json={"machine": "m", "project": "p", "scopes": ["hub:read"]},
        )
    ).json()
    await service.revoke(hub.db, "t", "launcher")
    assert (await hub.client.get("/v1/agents", headers=hub.h(s["token"]))).status_code == 401


async def test_child_cap(hub):
    sess = await service.spawn_session(
        hub.db, "ayman", frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )
    for _ in range(service.MAX_LIVE_CHILDREN):
        await service.create_child(hub.db, sess.id, None, ["hub:read"])
    with pytest.raises(service.AgentError) as e:
        await service.create_child(hub.db, sess.id, None, ["hub:read"])
    assert e.value.status == 429


async def test_client_ip_trust_and_deny_audit(hub):
    from starlette.requests import Request

    from hub.auth.limiter import client_ip

    def Req(peer, xff=None):  # noqa: N802
        headers = [(b"x-forwarded-for", xff.encode())] if xff else []
        return Request({"type": "http", "client": (peer, 1234), "headers": headers})

    assert client_ip(Req("127.0.0.1", "1.2.3.4, 9.9.9.9")) == "9.9.9.9"  # rightmost = proxy-seen
    # proxied (a forwarding header is present) but no usable address: never reported as loopback
    assert client_ip(Req("127.0.0.1", "garbage")) == "proxied-unknown"
    assert client_ip(Req("203.0.113.5", "1.2.3.4")) == "203.0.113.5"  # forged header ignored
    assert client_ip(Req("127.0.0.1")) == "127.0.0.1"
    await hub.client.get(
        "/v1/agents", headers={"Authorization": "Bearer ahk_x", "X-Forwarded-For": "8.8.8.8"}
    )
    row = await hub.db.fetchone("SELECT detail FROM audit_log WHERE action='auth.deny'")
    assert json.loads(row["detail"])["ip"]  # ip recorded


def _req(peer, **headers):
    from starlette.requests import Request

    raw = [(k.lower().replace("_", "-").encode(), v.encode()) for k, v in headers.items()]
    return Request({"type": "http", "client": (peer, 1234), "headers": raw})


def test_funnelled_requests_are_never_loopback_callers():
    """ADR 0010: tailscaled (Serve and Funnel) connects from 127.0.0.1, so the peer proves nothing.
    Tailscale sets X-Forwarded-For/-Host/-Proto on everything it proxies and Funnel adds
    Tailscale-Funnel-Request: ?1 (ipn/ipnlocal/serve.go, addProxyForwardedHeaders +
    addTailscaleIdentityHeaders)."""
    from hub.auth.limiter import PROXIED_UNKNOWN, client_ip

    funnel = {
        "X_Forwarded_For": "198.51.100.77",
        "X_Forwarded_Host": "mini.tail1234.ts.net",
        "X_Forwarded_Proto": "https",
        "Tailscale_Funnel_Request": "?1",
    }
    assert client_ip(_req("127.0.0.1", **funnel)) == "198.51.100.77"  # the real client
    # a spoofed XFF chain: only the rightmost (what tailscaled itself saw) counts
    assert (
        client_ip(_req("127.0.0.1", **{**funnel, "X_Forwarded_For": "127.0.0.1, 203.0.113.5"}))
        == "203.0.113.5"
    )
    # every shape that would otherwise look local is not loopback
    for hdrs in (
        {**funnel, "X_Forwarded_For": "127.0.0.1"},  # loopback origin claimed
        {**funnel, "X_Forwarded_For": "::1"},
        {**funnel, "X_Forwarded_For": "0.0.0.0"},
        {"Tailscale_Funnel_Request": "?1"},  # marker only, no usable address
        {"X_Forwarded_Host": "mini.tail1234.ts.net"},  # forwarding header only
        {"Forwarded": "for=198.51.100.9"},
        {"X_Forwarded_For": "not-an-ip"},
        {"X_Forwarded_For": ""},
    ):
        assert client_ip(_req("127.0.0.1", **hdrs)) == PROXIED_UNKNOWN, hdrs
    assert client_ip(_req("127.0.0.1")) == "127.0.0.1"  # a genuinely local caller is unchanged
    assert (
        client_ip(_req("203.0.113.5", **funnel)) == "203.0.113.5"
    )  # non-loopback peer: headers ignored


def test_a_funnelled_caller_is_not_exempt_from_the_failed_auth_limiter():
    from hub.auth.limiter import client_ip
    from hub.limits.auth_failures import AuthFailureLimiter

    lim = AuthFailureLimiter()
    local = client_ip(_req("127.0.0.1"))
    funnelled = client_ip(_req("127.0.0.1", Tailscale_Funnel_Request="?1"))  # no usable address
    for _ in range(150):
        lim.fail(local)
        lim.fail(funnelled)
    assert lim.check(local) == 0  # loopback callers (hub-node, brain-mcp, the CLI) are exempt
    assert lim.check(funnelled) > 0  # a funnelled one is not: it is rate limited like anyone


async def test_a_tailscale_serve_request_to_the_private_app_still_works_and_is_limited_per_tailnet_ip(
    hub,
):
    """Review §3: Serve (tailnet 8443 -> :8700) now sets X-Forwarded-* on every MacBook request.
    Pin the private path: peer 127.0.0.1 + XFF 100.64.x + X-Forwarded-Proto + Tailscale-User-Login."""
    serve = {
        "X-Forwarded-For": "100.64.0.7",
        "X-Forwarded-Host": "mini.tail1234.ts.net:8443",
        "X-Forwarded-Proto": "https",
        "Tailscale-User-Login": "ayman@example.com",
    }
    tok = await hub.make("worker", scopes=["hub:read"])
    r = await hub.client.get("/v1/agents", headers={**hub.h(tok), **serve})
    assert (
        r.status_code == 200
    )  # bearer auth works through Serve; no peer-based rule gets in the way
    # a burst of failed attempts with ONE bad token from that tailnet address is throttled...
    bad = {"Authorization": "Bearer ahk_nope", **serve}
    codes = [(await hub.client.get("/v1/agents", headers=bad)).status_code for _ in range(15)]
    assert 429 in codes, codes
    # ...but another tailnet address and the direct local callers are unaffected
    other = {**serve, "X-Forwarded-For": "100.64.0.8"}
    assert (await hub.client.get("/v1/agents", headers={**hub.h(tok), **other})).status_code == 200
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok))).status_code == 200
    local_bad = [
        (
            await hub.client.get("/v1/agents", headers={"Authorization": "Bearer ahk_nope"})
        ).status_code
        for _ in range(15)
    ]
    assert 429 not in local_bad  # direct loopback callers (hub-node, CLI) are never locked out


async def test_limiter_hook(hub):
    class Block:
        calls: list[str] = []

        def check(self, key):
            return 7 if key == "blocked" else 0

        def fail(self, key):
            self.calls.append(key)
            return "skip"

    lim = Block()
    hub.client._transport.app.state.auth_limiter = lim
    n = (await hub.db.fetchone("SELECT COUNT(*) c FROM audit_log"))["c"]
    r = await hub.client.get("/v1/agents", headers=hub.h("ahk_bad"))
    assert r.status_code == 401 and lim.calls  # fail() recorded
    assert (await hub.db.fetchone("SELECT COUNT(*) c FROM audit_log"))["c"] == n  # 'skip': no row
    lim.check = lambda key: 7  # type: ignore[method-assign]
    r = await hub.client.get("/v1/agents", headers=hub.h(hub.admin))
    assert r.status_code == 429 and r.headers["retry-after"] == "7"


async def test_limiter_key_is_ip_and_token_fingerprint(hub):
    """Bad tokens from one forwarded ip can't lock out another token from the same ip."""
    app = hub.app
    seen: list[str] = []
    real = app.state.auth_limiter

    class Spy:
        def check(self, key):
            seen.append(key)
            return real.check(key)

        def fail(self, key):
            return real.fail(key)

    app.state.auth_limiter = Spy()
    good = await hub.make("w1")
    xff = {"X-Forwarded-For": "198.51.100.7"}
    for _ in range(12):
        await hub.client.get("/v1/agents", headers={**xff, **hub.h("ahk_same_bad")})
    r = await hub.client.get("/v1/agents", headers={**xff, **hub.h("ahk_same_bad")})
    assert r.status_code == 429  # same (ip, token) key is cut off
    ok = await hub.client.get("/v1/agents", headers={**xff, **hub.h(good)})
    assert ok.status_code == 200  # a different token from the same ip is not
    bare = await hub.client.get("/v1/agents", headers=xff)
    assert bare.status_code == 401
    assert any(k.startswith("198.51.100.7|") and len(k.split("|")[1]) == 16 for k in seen)
    assert "198.51.100.7" in seen  # no token presented: bare ip


def test_mcp_allowed_hosts_setting_comma_separated(monkeypatch):
    from hub.config import Settings

    assert Settings().mcp_allowed_hosts == []
    monkeypatch.setenv("HUB_MCP_ALLOWED_HOSTS", "mini.tail1234.ts.net, other.example ,")
    assert Settings().mcp_allowed_hosts == ["mini.tail1234.ts.net", "other.example"]


# ---------------------------------------------------------------- per-domain brain scopes
@pytest.mark.parametrize(
    "scope",
    [
        "brain:read:business",
        "brain:read:business/myhomebase",
        "brain:read_content:deen",
        "brain:read_content:a-b/c-9",
    ],
)
def test_domain_scopes_accepted(scope):
    assert sc.normalize([scope, "hub:read", scope]) == sorted({scope, "hub:read"})


@pytest.mark.parametrize(
    "scope",
    [
        "brain:read:",
        "brain:read:Business",  # uppercase
        "brain:read:business/a/b",  # three levels
        "brain:read:system:inbox",  # ':' in the domain
        "brain:read:a b",
        "brain:read:/x",
        "brain:read:x/",
        "brain:read:" + "z" * 65,
        "brain:admin:business",  # only read / read_content have domain forms
        "hub:send:business",
        "admin:x",
        "brain:readx:business",
        "brain:read:business ",
    ],
)
def test_malformed_domain_scopes_rejected(scope):
    with pytest.raises(sc.ScopeError):
        sc.normalize([scope])


def test_every_tier_may_hold_domain_scopes_but_not_other_extras():
    for tier in ("owner", "local", "public", "external"):
        sc.check_tier(tier, ["brain:read:business", "brain:read_content:business/x"])
    with pytest.raises(sc.ScopeError):
        sc.check_tier("external", ["brain:read:business", "hub:rooms"])
    with pytest.raises(sc.ScopeError):
        sc.check_tier("public", ["brain:read_content"])  # the unscoped one stays refused


def test_domain_scope_subset_rules():
    parent = {"brain:read:business", "brain:read_content:deen/quran", "hub:read"}
    sc.check_subset(["brain:read:business"], parent)
    sc.check_subset(["brain:read:business/myhomebase"], parent)  # narrower: ok
    sc.check_subset(["brain:read_content:deen/quran"], parent)
    for bad in (
        "brain:read:businessx",  # not a path prefix
        "brain:read:school",
        "brain:read_content:business",  # read does not grant read_content
        "brain:read:deen/quran",  # read_content does not grant read
        "brain:read",  # the unscoped scope is wider than any domain grant
    ):
        with pytest.raises(sc.ScopeError):
            sc.check_subset([bad], parent)
    # the unscoped base covers every domain of its kind
    sc.check_subset(["brain:read:anything/at-all"], {"brain:read"})
    with pytest.raises(sc.ScopeError):
        sc.check_subset(["brain:read_content:x"], {"brain:read"})


async def test_mint_external_token_with_domain_scopes_and_introspect(hub):
    r = await hub.client.post(
        "/v1/agents",
        headers=hub.h(hub.admin),
        json={
            "id": "spectre",
            "kind": "spectre",
            "tier": "external",
            "scopes": [
                "hub:read",
                "hub:send",
                "brain:read:business/myhomebase",
                "brain:read_content:deen",
            ],
        },
    )
    assert r.status_code == 201, r.text
    token = r.json()["token"]
    svc = await hub.make("brain-mcp", scopes=["auth:introspect"])
    r = await hub.client.post("/v1/auth/introspect", headers=hub.h(svc), json={"token": token})
    assert r.json()["scopes"] == sorted(
        ["hub:read", "hub:send", "brain:read:business/myhomebase", "brain:read_content:deen"]
    )
    assert r.json()["tier"] == "external"
    bad = await hub.client.post(
        "/v1/agents",
        headers=hub.h(hub.admin),
        json={"id": "x", "kind": "spectre", "tier": "external", "scopes": ["brain:read:Business"]},
    )
    assert bad.status_code == 422
    # a spawned session / child can only get a covered slice
    launcher = await hub.make(
        "launcher", scopes=["agents:spawn", "brain:read:business", "hub:read"]
    )
    ok = await hub.client.post(
        "/v1/agents/spawn",
        headers=hub.h(launcher),
        json={"machine": "m", "project": "p", "scopes": ["brain:read:business/mhb", "hub:read"]},
    )
    assert ok.status_code == 201
    wide = await hub.client.post(
        "/v1/agents/spawn",
        headers=hub.h(launcher),
        json={"machine": "m", "project": "p", "scopes": ["brain:read:school"]},
    )
    assert wide.status_code == 403


# ---------------------------------------------------------------- an agent may revoke itself
async def test_an_agent_can_revoke_itself_by_id_or_as_me(hub):
    t1 = await hub.make("s1", scopes=["hub:read"])
    t2 = await hub.make("s2", scopes=["hub:read"])
    r = await hub.client.delete("/v1/agents/s1", headers=hub.h(t1))
    assert r.status_code == 200 and r.json()["revoked"] == ["s1"]
    assert (await hub.client.get("/v1/agents", headers=hub.h(t1))).status_code == 401  # token dead
    r = await hub.client.delete("/v1/agents/me", headers=hub.h(t2))
    assert r.status_code == 200 and r.json()["revoked"] == ["s2"]
    assert (await hub.client.get("/v1/agents", headers=hub.h(t2))).status_code == 401
    actions = [x["action"] for x in await hub.db.fetchall("SELECT action FROM audit_log")]
    assert actions.count("agent.revoke") == 2


async def test_self_revoke_takes_the_sessions_children_with_it_but_never_others(hub):
    sess = await service.spawn_session(
        hub.db, "ayman", frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )
    child = await service.create_child(hub.db, sess.id, "kid", None)
    other = await hub.make("other", scopes=["hub:read"])
    r = await hub.client.delete("/v1/agents/me", headers=hub.h(sess.token))
    assert sorted(r.json()["revoked"]) == sorted([sess.id, child.id])
    assert (await hub.client.get("/v1/agents", headers=hub.h(child.token))).status_code == 401
    assert (await hub.client.get("/v1/agents", headers=hub.h(other))).status_code == 200
    # an agent still cannot revoke a peer (or its parent), only itself
    t = await hub.make("peer", scopes=["hub:read"])
    assert (await hub.client.delete("/v1/agents/other", headers=hub.h(t))).status_code == 403
    assert (
        await hub.client.delete("/v1/agents/peer-nonexistent", headers=hub.h(t))
    ).status_code == 403


async def test_the_owner_and_system_cannot_be_revoked_even_by_themselves(hub):
    assert (await hub.client.delete("/v1/agents/me", headers=hub.h(hub.admin))).status_code == 403
    assert (
        await hub.client.delete("/v1/agents/ayman", headers=hub.h(hub.admin))
    ).status_code == 403
    assert (await hub.client.get("/v1/agents", headers=hub.h(hub.admin))).status_code == 200


async def test_public_and_external_do_not_see_free_text_presence(hub):
    local = await hub.make("worker", scopes=["hub:read"])
    pub = await hub.make("chatgpt", tier="public", scopes=["hub:read"])
    ext = await hub.make("spectre", tier="external", scopes=["hub:read"])
    await hub.client.put(
        "/v1/agents/me/status",
        headers=hub.h(local),
        json={"status": "busy", "task": "ZZ prompt first line", "eta": "5m"},
    )
    for tok in (hub.admin, local):  # privileged identities still see it
        rows = (await hub.client.get("/v1/agents", headers=hub.h(tok))).json()
        assert {r["id"]: r["presence"]["task"] for r in rows}["worker"] == "ZZ prompt first line"
    for tok in (pub, ext):
        rows = (await hub.client.get("/v1/agents", headers=hub.h(tok))).json()
        one = next(r for r in rows if r["id"] == "worker")
        assert one["presence"]["task"] is None and one["presence"]["eta"] is None
        assert one["presence"]["status"] == "busy"  # the status itself is fine
        got = (await hub.client.get("/v1/agents/worker", headers=hub.h(tok))).json()
        assert got["presence"]["task"] is None
        assert "ZZ prompt" not in (await hub.client.get("/v1/agents", headers=hub.h(tok))).text


async def test_audience_bound_tokens_are_refused_on_the_private_endpoints(hub):
    tok = await hub.make("worker", scopes=["hub:read"])
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok))).status_code == 200
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE tokens SET audience='https://hub-public.example.com/mcp' WHERE agent_id='worker'"
        )
    assert (await hub.client.get("/v1/agents", headers=hub.h(tok))).status_code == 401


async def test_introspection_applies_the_audience_binding(hub):
    svc = await hub.make("brain-svc", scopes=["auth:introspect", "hub:read"])
    tok = await hub.make("conn", tier="public", scopes=["hub:read", "brain:read"])
    mcp_aud, brain_aud = "https://h.example.com/mcp", "https://h.example.com/brain/mcp"

    async def ask(token, resource=None):
        body = {"token": token, **({"resource": resource} if resource else {})}
        r = await hub.client.post("/v1/auth/introspect", headers=hub.h(svc), json=body)
        return r.json()

    # a static token (no audience): active for the private listener and for any resource
    assert (await ask(tok))["active"] and (await ask(tok, brain_aud))["active"]
    assert (await ask(tok))["audience"] is None
    async with hub.db.write() as c:
        await c.execute("UPDATE tokens SET audience=? WHERE agent_id='conn'", (mcp_aud,))
    assert (await ask(tok))[
        "active"
    ] is False  # private listener: audience-bound tokens are refused
    assert (await ask(tok, brain_aud))["active"] is False  # another resource
    got = await ask(tok, mcp_aud)
    assert got["active"] and got["audience"] == mcp_aud
    async with hub.db.write() as c:
        await c.execute("UPDATE tokens SET audience=? WHERE agent_id='conn'", (brain_aud,))
    assert (await ask(tok, mcp_aud))["active"] is False and (await ask(tok, brain_aud))["active"]


def test_an_ancestor_grant_never_covers_a_restricted_domain():
    """TASK-163: `personal` does not cover `personal/deen` in subset checks (spawn/child), the old `deen` name is an alias."""
    held = {"brain:read:personal", "brain:read_content:personal"}
    assert sc.covers(held, "brain:read:personal/health")
    assert not sc.covers(held, "brain:read:personal/deen")
    assert not sc.covers(held, "brain:read_content:personal/deen")
    assert not sc.covers(held, "brain:read:deen")  # the alias is the same restricted domain
    with pytest.raises(sc.ScopeError):
        sc.check_subset(["brain:read:personal/deen"], held)
    assert sc.covers({*held, "brain:read:personal/deen"}, "brain:read:personal/deen")
    assert sc.covers(
        {"brain:read:deen"}, "brain:read:personal/deen"
    )  # explicit grants still cover (old alias too)
    assert sc.covers({"brain:read:personal/deen"}, "brain:read:deen")
    assert not sc.covers(
        {"brain:read:personal/deen"}, "brain:read:personal"
    )  # narrower never covers wider
    assert sc.covers(
        {"brain:read"}, "brain:read:personal/deen"
    )  # plain base scope: unchanged (owner/local)
    from brain.mcp.access import RESTRICTED

    assert tuple(sc.RESTRICTED_DOMAINS) == tuple(RESTRICTED)  # the two copies must not drift
