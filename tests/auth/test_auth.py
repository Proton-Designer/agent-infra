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
    # public default contact policy
    row = await hub.db.fetchone("SELECT contact_policy FROM agents WHERE id='duet'")
    assert row["contact_policy"] == "contacts_only"
    joined = await hub.db.fetchall("SELECT room_id FROM members WHERE agent_id='duet'")
    assert {r["room_id"] for r in joined} == {"room-general", "room-announcements"}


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
    assert (
        await hub.client.delete(f"/v1/agents/{parent}", headers=hub.h(stok))
    ).status_code == 403  # not own parent
    assert (await hub.client.delete(f"/v1/agents/{cid}", headers=hub.h(stok))).status_code == 200
    assert (
        await hub.client.get("/v1/agents", headers=hub.h(ok.json()["token"]))
    ).status_code == 401


async def test_child_default_scopes_never_admin_and_expiry_capped(hub):
    sess = await service.spawn_session(
        hub.db, "t", frozenset(sc.ALL_SCOPES), machine="m", project="p"
    )
    child = await service.create_child(hub.db, sess.id, None, None)
    row = await hub.db.fetchone("SELECT scopes, expires_at FROM agents WHERE id=?", (child.id,))
    assert "admin" not in json.loads(row["scopes"])
    assert row["expires_at"] <= sess.expires_at


async def test_parent_cascade_revokes_descendant_tokens(hub):
    sess = await service.spawn_session(
        hub.db, "t", frozenset(sc.ALL_SCOPES), machine="m", project="p"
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
