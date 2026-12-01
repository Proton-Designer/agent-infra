"""The team provisioner (scope hub:provision, tier local, no admin): what it may and may not do (TASK-150 lead decision)."""

from __future__ import annotations

import pytest

from tests.teams.conftest import make_team

PROV = ["hub:read", "hub:send", "hub:teams", "hub:directives", "hub:provision"]
OK = {"kind": "claude_code", "tier": "local", "scopes": ["hub:read", "hub:send", "hub:tasks"]}


@pytest.fixture
async def setup(hub):
    t = await make_team(hub)
    t.tok["prov"] = await hub.make("team-provisioner", scopes=PROV)
    t.tok["prov2"] = await hub.make("other-provisioner", scopes=PROV)
    async with (
        hub.db.write() as c
    ):  # a supervisor serves one machine (the hub binds it): these two serve the Mini
        await c.execute(
            "UPDATE agents SET machine='mini' WHERE id IN ('team-provisioner','other-provisioner')"
        )
    for aid, role in (
        ("kg2-engineer-9", "engineer"),
        ("kg2-lead-9", "manager"),
        ("kg2-engineer-8", "engineer"),
    ):
        r = await t.call(
            "owner",
            "POST",
            "/v1/teams/kg2/members",
            json={
                "agent_id": aid,
                "role_title": "x",
                "role_key": role,
                "parent_agent_id": "kg2-lead-1",
                "model": "sonnet",
            },
        )
        assert r.status_code == 201, (
            r.text
        )  # reserved by the hub: the only ids the provisioner may create
    return t


async def mk(t, who="prov", **kw):
    return await t.call(who, "POST", "/v1/agents", json={"id": "kg2-engineer-9", **OK, **kw})


async def test_scope_tiers_and_not_delegated():
    from hub.auth import scopes as sc

    assert "hub:provision" in sc.ALL_SCOPES
    assert (
        "hub:provision" in sc.TIER_MAX_SCOPES["local"]
        and "hub:provision" in sc.TIER_MAX_SCOPES["owner"]
    )
    assert "hub:teams" in sc.TIER_MAX_SCOPES["local"]
    for tier in ("public", "external"):
        assert (
            "hub:provision" not in sc.TIER_MAX_SCOPES[tier]
            and "hub:teams" not in sc.TIER_MAX_SCOPES[tier]
        )
    assert "hub:provision" not in sc.SESSION_DEFAULT_SCOPES
    assert {
        "hub:provision",
        "hub:teams",
    } <= sc.NEVER_DELEGATED  # never handed to spawned sessions/children


async def test_provisioner_creates_a_member_identity_and_records_who(setup, hub):
    t = setup
    r = await mk(t)
    assert r.status_code == 201, r.text
    assert r.json()["id"] == "kg2-engineer-9" and r.json()["token"]
    row = await hub.db.fetchone(
        "SELECT created_by, trust_tier, kind, scopes FROM agents WHERE id='kg2-engineer-9'"
    )
    assert (row["created_by"], row["trust_tier"], row["kind"]) == (
        "team-provisioner",
        "local",
        "claude_code",
    )
    # the new identity works with the scopes it was given and nothing more
    tok = r.json()["token"]
    assert (await hub.client.get("/v1/teams", headers=hub.h(tok))).status_code == 200
    assert (
        await hub.client.post(
            "/v1/directives",
            headers=hub.h(tok),
            json={"title": "x", "definition_of_done": "y", "assign": {"team_id": "kg2"}},
        )
    ).status_code == 403
    # all of these are the scopes a lead gets
    r = await mk(
        t,
        id="kg2-lead-9",
        scopes=["hub:read", "hub:send", "hub:rooms", "hub:tasks", "hub:directives"],
    )
    assert r.status_code == 201


@pytest.mark.parametrize(
    "patch",
    [
        {"kind": "sdk_worker"}, {"kind": "human"}, {"kind": "system"}, {"kind": "voice"},
        {"tier": "owner"}, {"tier": "public"}, {"tier": "external"},
        {"scopes": ["admin"]}, {"scopes": ["hub:teams"]}, {"scopes": ["hub:provision"]}, {"scopes": ["hub:goals"]},
        {"scopes": ["hub:read", "agents:spawn"]}, {"scopes": ["brain:admin"]}, {"scopes": ["hub:read", "hub:teams"]}, {"scopes": "hub:read"},
        {"id": "jarvis-orch"}, {"id": "ayman"}, {"id": "nosuchteam-engineer-1"}, {"id": "kg2engineer"}, {"id": "kg-engineer-1"},
        {"id": "kg2"}, {"id": "kg2-engineer-77"},  # right prefix, never reserved
        {"wake": {"type": "http", "target": {"url": "https://evil.example/"}}}, {"agent_card": {"name": "x"}}, {"contact_policy": "open"},
    ],
)  # fmt: skip
async def test_every_refusal(setup, hub, patch):
    r = await mk(setup, **patch)
    assert r.status_code in (403, 409, 422), (patch, r.status_code, r.text)
    assert not await hub.db.fetchone(
        "SELECT 1 FROM agents WHERE id=? AND created_by IS NOT NULL",
        (patch.get("id", "kg2-engineer-9"),),
    ) or patch.get("id") in (None,)
    if r.status_code == 403:  # a denial is audited
        assert await hub.db.fetchone(
            "SELECT 1 FROM audit_log WHERE action='auth.deny' AND agent_id='team-provisioner'"
        )


async def test_prefix_needs_an_existing_unarchived_team(setup, hub):
    t = setup
    assert (await mk(t, id="gone-engineer-1")).status_code == 403
    assert (await t.call("owner", "DELETE", "/v1/teams/kg2")).status_code == 204
    assert (await mk(t)).status_code == 403  # archived team: no new identities


async def test_other_callers_cannot_use_the_provisioner_path(setup, hub):
    t = setup
    for who in ("e1", "lead", "director", "outsider", "noscope"):
        r = await mk(t, who=who, id="kg2-engineer-8")
        assert r.status_code == 403, (who, r.status_code)
    assert (await hub.client.post("/v1/agents", json={"id": "kg2-x-1", **OK})).status_code == 401
    # admin keeps its ordinary power (any kind/tier/scopes)
    r = await t.call(
        "admin",
        "POST",
        "/v1/agents",
        json={"id": "adm-made", "kind": "sdk_worker", "tier": "local", "scopes": ["hub:read"]},
    )
    assert r.status_code == 201
    assert (await hub.db.fetchone("SELECT created_by FROM agents WHERE id='adm-made'"))[
        "created_by"
    ] is None  # admin-created: not a provisioner's to touch


async def test_rotate_and_revoke_only_what_it_created(setup, hub):
    t = setup
    made = (await mk(t)).json()
    # rotate: own creation yes; anyone else's no (members, leads, admin-created, itself-not-created, other provisioner)
    r = await t.call("prov", "POST", "/v1/agents/kg2-engineer-9/token/rotate")
    assert r.status_code == 200 and r.json()["token"] != made["token"]
    assert (
        await hub.client.get("/v1/teams", headers=hub.h(made["token"]))
    ).status_code == 401  # old token revoked
    for target in ("kg2-engineer-1", "kg2-lead-1", "ayman", "team-provisioner", "outsider"):
        assert (
            await t.call("prov", "POST", f"/v1/agents/{target}/token/rotate")
        ).status_code == 403, target
    assert (
        await t.call("prov2", "POST", "/v1/agents/kg2-engineer-9/token/rotate")
    ).status_code == 403  # created by `prov`, not prov2
    assert (
        await t.call("prov", "POST", "/v1/agents/ghost/token/rotate")
    ).status_code == 404  # missing: teardown treats 404 as already gone
    assert (await t.call("prov", "DELETE", "/v1/agents/ghost")).status_code == 404
    assert (await t.call("e1", "POST", "/v1/agents/kg2-engineer-9/token/rotate")).status_code == 403
    # revoke
    for target in (
        "kg2-engineer-1",
        "kg2-lead-1",
        "ayman",
        "outsider",
    ):  # (an agent may always revoke itself: existing rule)
        assert (await t.call("prov", "DELETE", f"/v1/agents/{target}")).status_code == 403, target
    assert (await t.call("prov2", "DELETE", "/v1/agents/kg2-engineer-9")).status_code == 403
    assert (await t.call("prov", "DELETE", "/v1/agents/kg2-engineer-9")).status_code == 200
    assert (await hub.db.fetchone("SELECT revoked_at FROM agents WHERE id='kg2-engineer-9'"))[
        "revoked_at"
    ]
    assert (await t.call("prov", "POST", "/v1/agents/kg2-engineer-9/token/rotate")).status_code in (
        403,
        404,
    )


async def test_a_provisioner_with_admin_is_just_an_admin(hub):
    t = await make_team(
        hub
    )  # admin tokens are owner-tier: they keep ordinary admin rules, hub:provision adds nothing
    from hub.agents import service

    tok = (
        await service.create_permanent(
            hub.db,
            "t",
            id="adm2",
            kind="sdk_worker",
            tier="owner",
            scopes=["admin", "hub:provision", "hub:read"],
            allow_owner=True,
        )
    ).token
    r = await hub.client.post(
        "/v1/agents",
        headers=hub.h(tok),
        json={"id": "free-form", "kind": "sdk_worker", "tier": "local", "scopes": ["hub:read"]},
    )
    assert r.status_code == 201
    _ = t
