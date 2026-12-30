"""TASK-139: one hub identity per cloud agent. claude.ai uses ONE client_id for every connector, so identity cannot be keyed by
client: the owner creates a slot, its address (/a/<slug>/mcp) carries the identity, and tokens are bound to that address."""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlsplit

import pytest

from hub.agents import service as agents
from hub.oauth import service, slots
from tests.public.test_oauth import (
    CHALLENGE,
    GEMINI_CB,
    INIT,
    MCP_HDR,
    ORIGIN,
    VERIFIER,
    register,
)
from tests.public.test_oauth import rig as plain_client_rig  # noqa: F401  (fixture, reached through getfixturevalue)
from tests.public.test_oauth_auto_approve import CLAUDE, CLAUDE_CB, make_rig

DUET_AGENT = "oauth-claude-ai-cb7f"


@pytest.fixture
async def auto_rig(tmp_path):  # claude.ai and chatgpt.com allow-listed (the defaults)
    async for r in make_rig(tmp_path, None):
        yield r


@pytest.fixture
def plain_rig(request):  # a client that is NOT allow-listed: the owner approves
    return request.getfixturevalue("plain_client_rig")


def bearer(tok: dict) -> dict:
    return {"Authorization": f"Bearer {tok['access_token']}", **MCP_HDR}


async def signin(
    rig, resource: str, client_id=CLAUDE, cb=CLAUDE_CB, approve=False, kind="claude_app"
) -> dict:
    """The whole OAuth dance for a client on a resource; returns the token response."""
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": cb, "state": "s",
         "code_challenge": CHALLENGE, "code_challenge_method": "S256", "scope": "hub:read",
         "resource": resource}  # fmt: skip
    r = await rig.client.get("/oauth/authorize", params=q)
    assert r.status_code == 200, r.text
    rid = (
        await rig.hub.db.fetchone(
            "SELECT id FROM oauth_requests ORDER BY created_at DESC, id DESC LIMIT 1"
        )
    )["id"]
    secret = r.text.split('data-secret="')[1].split('"')[0]
    if approve:
        await service.approve(rig.hub.db, "ayman", rid, ["hub:read", "hub:send"], kind)
    out = (await rig.client.post("/oauth/poll", json={"id": rid, "secret": secret})).json()
    code = parse_qs(urlsplit(out["redirect"]).query)["code"][0]
    t = await rig.client.post(
        "/oauth/token",
        data={"grant_type": "authorization_code", "code": code, "client_id": client_id, "redirect_uri": cb,
              "code_verifier": VERIFIER, "resource": resource},
    )  # fmt: skip
    assert t.status_code == 200, t.text
    return t.json()


async def mk(rig, name: str, kind="claude_app") -> str:
    return (await slots.create(rig.hub.db, "ayman", name, kind))["slug"]


async def whoami(rig, path: str, tok: dict) -> None:
    """A real tool call, which is what shows that a new address works."""
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "whoami", "arguments": {}}}  # fmt: skip
    r = await rig.client.post(path, json=call, headers=bearer(tok))
    assert r.status_code == 200 and '"isError":true' not in r.text, r.text


async def status(rig, path: str, tok: dict) -> int:
    return (await rig.client.post(path, json=INIT, headers=bearer(tok))).status_code


async def test_unknown_slug_is_a_404_everywhere_and_nobody_can_mint_an_identity_by_inventing_a_url(
    auto_rig,
):
    rig = auto_rig
    for path in ("/a/ghost/mcp", "/a/ghost/brain/mcp"):
        assert (await rig.client.post(path, json=INIT, headers=MCP_HDR)).status_code == 404
    assert (
        await rig.client.get("/.well-known/oauth-protected-resource/a/ghost/mcp")
    ).status_code == 404
    r = await rig.client.get(
        "/oauth/authorize",
        params={"response_type": "code", "client_id": CLAUDE, "redirect_uri": CLAUDE_CB, "code_challenge": CHALLENGE,
                "code_challenge_method": "S256", "resource": f"{ORIGIN}/a/ghost/mcp"},
    )  # fmt: skip
    assert r.status_code == 302 and "error=invalid_target" in r.headers["location"]
    assert await rig.hub.db.fetchone("SELECT 1 FROM agents WHERE id='cloud-ghost'") is None
    slug = await mk(rig, "Research Claude")
    assert slug == "research-claude"
    prm = (await rig.client.get(f"/.well-known/oauth-protected-resource/a/{slug}/mcp")).json()
    assert prm["resource"] == f"{ORIGIN}/a/{slug}/mcp" and prm["authorization_servers"]
    assert (
        await rig.client.post(f"/a/{slug}/mcp", json=INIT, headers=MCP_HDR)
    ).status_code == 401  # known slot: asks for a token


async def test_two_slots_with_the_same_client_id_get_two_agents(auto_rig):
    rig = auto_rig
    a, b = await mk(rig, "Alpha"), await mk(rig, "Beta", "claude_app")
    ta, tb = await signin(rig, f"{ORIGIN}/a/{a}/mcp"), await signin(rig, f"{ORIGIN}/a/{b}/mcp")
    rows = await rig.hub.db.fetchall(
        "SELECT client_id, slot, agent_id FROM oauth_grants ORDER BY slot"
    )
    assert [(r["client_id"], r["slot"], r["agent_id"]) for r in rows] == [
        (CLAUDE, "alpha", "cloud-alpha"), (CLAUDE, "beta", "cloud-beta")]  # fmt: skip
    ag = await rig.hub.db.fetchone(
        "SELECT display_name, kind, trust_tier FROM agents WHERE id='cloud-alpha'"
    )
    assert (ag["display_name"], ag["kind"], ag["trust_tier"]) == ("Alpha", "claude_app", "public")
    s = await slots.get(rig.hub.db, a)
    assert s and s["agent_id"] == "cloud-alpha" and s["bound_at"]
    assert (
        await status(rig, f"/a/{a}/mcp", ta) == 200 and await status(rig, f"/a/{b}/mcp", tb) == 200
    )
    # a later sign-in on the same slot reuses its agent
    await signin(rig, f"{ORIGIN}/a/{a}/mcp")
    assert (await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM agents WHERE id LIKE 'cloud-%'"))[
        "n"
    ] == 2
    # and the classic /mcp is a third, separate identity
    tm = await signin(rig, f"{ORIGIN}/mcp")
    g = await rig.hub.db.fetchone(
        "SELECT agent_id FROM oauth_grants WHERE client_id=? AND slot=''", (CLAUDE,)
    )
    assert (
        g["agent_id"] not in ("cloud-alpha", "cloud-beta") and await status(rig, "/mcp", tm) == 200
    )


async def test_tokens_are_bound_to_their_slot_resource(auto_rig):
    rig = auto_rig
    a, b = await mk(rig, "Alpha"), await mk(rig, "Beta")
    ta, tm = await signin(rig, f"{ORIGIN}/a/{a}/mcp"), await signin(rig, f"{ORIGIN}/mcp")
    assert await status(rig, f"/a/{a}/mcp", ta) == 200
    assert await status(rig, f"/a/{b}/mcp", ta) == 401  # another slot
    assert await status(rig, "/mcp", ta) == 401  # the classic resource
    assert await status(rig, "/brain/mcp", ta) == 401
    assert await status(rig, f"/a/{a}/mcp", tm) == 401  # and the other way round
    aud = await rig.hub.db.fetchone(
        "SELECT audience FROM tokens WHERE agent_id='cloud-alpha' AND audience IS NOT NULL"
    )
    assert aud["audience"] == f"{ORIGIN}/a/{a}/mcp"
    # a static (audience-less) token of a public agent is not accepted on a slot address
    static = await agents.create_permanent(
        rig.hub.db, None, id="static-pub", kind="claude_app", tier="public", scopes=["hub:read"]
    )
    r = await rig.client.post(
        f"/a/{a}/mcp", json=INIT, headers={"Authorization": f"Bearer {static.token}", **MCP_HDR}
    )
    assert r.status_code == 401
    # the code is for one resource: redeeming it for another is refused
    q = {"response_type": "code", "client_id": CLAUDE, "redirect_uri": CLAUDE_CB, "code_challenge": CHALLENGE,
         "code_challenge_method": "S256", "resource": f"{ORIGIN}/a/{a}/mcp"}  # fmt: skip
    page = await rig.client.get("/oauth/authorize", params=q)
    rid = (
        await rig.hub.db.fetchone(
            "SELECT id FROM oauth_requests ORDER BY created_at DESC, id DESC LIMIT 1"
        )
    )["id"]
    out = (
        await rig.client.post(
            "/oauth/poll",
            json={"id": rid, "secret": page.text.split('data-secret="')[1].split('"')[0]},
        )
    ).json()
    code = parse_qs(urlsplit(out["redirect"]).query)["code"][0]
    bad = await rig.client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code, "client_id": CLAUDE,
                                                      "redirect_uri": CLAUDE_CB, "code_verifier": VERIFIER, "resource": f"{ORIGIN}/a/{b}/mcp"})  # fmt: skip
    assert bad.status_code == 400 and bad.json()["error"] == "invalid_target"


async def test_refresh_keeps_the_slot(auto_rig):
    rig = auto_rig
    a, b = await mk(rig, "Alpha"), await mk(rig, "Beta")
    tok = await signin(rig, f"{ORIGIN}/a/{a}/mcp")
    r = await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": tok["refresh_token"],
            "client_id": CLAUDE,
        },
    )
    assert r.status_code == 200, r.text
    new = r.json()
    assert (
        await status(rig, f"/a/{a}/mcp", new) == 200
        and await status(rig, f"/a/{b}/mcp", new) == 401
    )
    assert await status(rig, "/mcp", new) == 401
    row = await rig.hub.db.fetchone(
        "SELECT resource, agent_id FROM oauth_refresh ORDER BY created_at DESC, id DESC LIMIT 1"
    )
    assert row["resource"] == f"{ORIGIN}/a/{a}/mcp" and row["agent_id"] == "cloud-alpha"
    wrong = await rig.client.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": new["refresh_token"],
                                                        "client_id": CLAUDE, "resource": f"{ORIGIN}/a/{b}/mcp"})  # fmt: skip
    assert wrong.status_code == 400 and wrong.json()["error"] == "invalid_target"


async def _seed_duet(rig) -> None:
    """Prod shape: Duet is the agent of claude.ai's classic /mcp grant, with an alias, a wake config and extra scopes."""
    await agents.create_permanent(rig.hub.db, None, id=DUET_AGENT, kind="claude_app", tier="public",
                                  scopes=["hub:read", "hub:send"], display_name="Duet")  # fmt: skip
    async with rig.hub.db.write() as c:
        await c.execute("INSERT INTO oauth_grants(client_id,slot,agent_id,client_name,redirect_uris,doc_hash,created_at)"
                        " VALUES (?,?,?,?,?,?,?)", (CLAUDE, "", DUET_AGENT, "Claude", json.dumps([CLAUDE_CB]), "", "2026-01-01T00:00:00Z"))  # fmt: skip
        await c.execute("INSERT INTO cloud_slots(slug,display_name,kind,agent_id,created_at,bound_at) VALUES ('duet','Duet','claude_app',?,?,?)",
                        (DUET_AGENT, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"))  # fmt: skip


async def test_the_duet_slot_reuses_the_existing_agent_and_finish_move_gives_plain_mcp_a_new_chat_identity(
    auto_rig,
):
    rig = auto_rig
    await _seed_duet(rig)
    before = json.loads(
        (await rig.hub.db.fetchone("SELECT scopes FROM agents WHERE id=?", (DUET_AGENT,)))["scopes"]
    )
    old = await signin(
        rig, f"{ORIGIN}/mcp"
    )  # the old connector still works (same agent, as before)
    assert (
        await rig.hub.db.fetchone(
            "SELECT agent_id FROM oauth_grants WHERE client_id=? AND slot=''", (CLAUDE,)
        )
    )["agent_id"] == DUET_AGENT
    new = await signin(rig, f"{ORIGIN}/a/duet/mcp")
    g = await rig.hub.db.fetchone(
        "SELECT agent_id FROM oauth_grants WHERE client_id=? AND slot='duet'", (CLAUDE,)
    )
    assert g["agent_id"] == DUET_AGENT  # the SAME agent: id, alias and wake config are untouched
    assert (await rig.hub.db.fetchone("SELECT COUNT(*) AS n FROM agents WHERE id LIKE 'cloud-%'"))[
        "n"
    ] == 0
    after = json.loads(
        (await rig.hub.db.fetchone("SELECT scopes FROM agents WHERE id=?", (DUET_AGENT,)))["scopes"]
    )
    assert set(before) <= set(after)
    assert await status(rig, "/mcp", old) == 200 and await status(rig, "/a/duet/mcp", new) == 200
    ai = await rig.hub.db.fetchone(
        "SELECT agent_id FROM tokens WHERE audience=?", (f"{ORIGIN}/a/duet/mcp",)
    )
    assert ai["agent_id"] == DUET_AGENT
    # Finish move: only the old grant goes; the slot keeps working; /mcp tokens end
    await whoami(rig, "/a/duet/mcp", new)
    assert await slots.finish_move(rig.hub.db, "ayman", "duet") == 1
    assert (
        await rig.hub.db.fetchone(
            "SELECT 1 FROM oauth_grants WHERE client_id=? AND slot=''", (CLAUDE,)
        )
        is None
    )
    assert await status(rig, "/mcp", old) == 401 and await status(rig, "/a/duet/mcp", new) == 200
    refresh = await rig.client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "refresh_token": old["refresh_token"],
            "client_id": CLAUDE,
        },
    )
    assert refresh.status_code == 400
    chat = await signin(rig, f"{ORIGIN}/mcp")  # a plain /mcp sign-in now is a NEW low-key identity
    g2 = await rig.hub.db.fetchone("SELECT g.agent_id, a.display_name, a.scopes FROM oauth_grants g JOIN agents a ON a.id=g.agent_id WHERE g.client_id=? AND g.slot=''", (CLAUDE,))  # fmt: skip
    assert g2["agent_id"] == "oauth-claude-ai-chat" and g2["display_name"] == "Claude chat"
    assert "brain:read:deen" not in json.loads(g2["scopes"])
    assert await status(rig, "/mcp", chat) == 200
    assert (
        await rig.hub.db.fetchone(
            "SELECT agent_id FROM oauth_grants WHERE client_id=? AND slot='duet'", (CLAUDE,)
        )
    )["agent_id"] == DUET_AGENT


async def test_finish_move_is_never_automatic_and_needs_a_bound_slot(auto_rig):
    rig = auto_rig
    await _seed_duet(rig)
    await signin(rig, f"{ORIGIN}/a/duet/mcp")
    assert await rig.hub.db.fetchone(
        "SELECT 1 FROM oauth_grants WHERE client_id=? AND slot=''", (CLAUDE,)
    )  # signing in on the slot detaches nothing
    s = await mk(rig, "Unbound")
    try:
        await slots.finish_move(rig.hub.db, "ayman", s)
        raise AssertionError("expected SlotError")
    except slots.SlotError:
        pass


async def test_a_gemini_dcr_client_works_on_a_slot_with_the_slots_name_and_kind(plain_rig):
    rig = plain_rig
    slug = await mk(rig, "Gem Agent", "gemini")
    reg = (await register(rig)).json()
    tok = await signin(
        rig,
        f"{ORIGIN}/a/{slug}/mcp",
        client_id=reg["client_id"],
        cb=GEMINI_CB,
        approve=True,
        kind="claude_app",
    )
    ag = await rig.hub.db.fetchone(
        "SELECT id, kind, display_name FROM agents WHERE id=?", (f"cloud-{slug}",)
    )
    assert (ag["kind"], ag["display_name"]) == (
        "gemini",
        "Gem Agent",
    )  # kind and name come from the slot, not from the approval form
    assert await status(rig, f"/a/{slug}/mcp", tok) == 200 and await status(rig, "/mcp", tok) == 401


async def test_slot_validation_and_a_revoked_slot_agent_is_not_silently_replaced(auto_rig):
    rig = auto_rig
    for bad in ("", "x", "!!!", "mcp"):
        try:
            await slots.create(rig.hub.db, "ayman", bad, "claude_app")
            raise AssertionError(bad)
        except slots.SlotError:
            pass
    try:
        await slots.create(rig.hub.db, "ayman", "Fine", "nope")
        raise AssertionError("kind")
    except slots.SlotError:
        pass
    a = await mk(rig, "Alpha")
    try:
        await mk(rig, "alpha")
        raise AssertionError("dup")
    except slots.SlotError:
        pass
    await signin(rig, f"{ORIGIN}/a/{a}/mcp")
    await service.revoke_connection(rig.hub.db, "ayman", "cloud-alpha")
    rows = await slots.listing(rig.hub.db, ORIGIN)
    assert rows[0]["active"] is False and rows[0]["url"] == f"{ORIGIN}/a/alpha/mcp"
    q = {"response_type": "code", "client_id": CLAUDE, "redirect_uri": CLAUDE_CB, "code_challenge": CHALLENGE,
         "code_challenge_method": "S256", "resource": f"{ORIGIN}/a/{a}/mcp"}  # fmt: skip
    r = await rig.client.get("/oauth/authorize", params=q)
    rid = (
        await rig.hub.db.fetchone(
            "SELECT id FROM oauth_requests ORDER BY created_at DESC, id DESC LIMIT 1"
        )
    )["id"]
    out = (
        await rig.client.post(
            "/oauth/poll",
            json={"id": rid, "secret": r.text.split('data-secret="')[1].split('"')[0]},
        )
    ).json()
    assert (
        out["status"] == "pending"
    )  # auto-approve refused (revoked agent): it waits for the owner, who can only deny it
    assert (
        await rig.hub.db.fetchone(
            "SELECT 1 FROM agents WHERE id LIKE 'cloud-%' AND revoked_at IS NULL"
        )
        is None
    )


async def test_console_adds_a_cloud_agent_shows_its_url_and_finish_move(auto_rig):
    rig = auto_rig
    h = {"HX-Request": "true"}
    rig.private.cookies.set("hub_session", rig.hub.admin, path="/dashboard")
    # owner only, CSRF-checked like every console write
    assert (
        await rig.private.post("/dashboard/oauth/slots", data={"name": "X1", "kind": "claude_app"})
    ).status_code == 403
    r = await rig.private.post(
        "/dashboard/oauth/slots", headers=h, data={"name": "Research Claude", "kind": "claude_app"}
    )
    assert (
        r.status_code == 200
        and f"{ORIGIN}/a/research-claude/mcp" in r.text
        and 'data-copy="' in r.text
    )
    assert "not signed in yet" in r.text and "Finish move" not in r.text
    bad = await rig.private.post(
        "/dashboard/oauth/slots", headers=h, data={"name": "Research Claude", "kind": "claude_app"}
    )
    assert "already exists" in bad.text
    await _seed_duet(rig)
    page = (await rig.private.get("/dashboard/fragments/oauth")).text
    assert (
        "Finish move" in page and f"{ORIGIN}/a/duet/mcp" in page
    )  # the legacy /mcp grant is still attached
    r = await rig.private.post("/dashboard/oauth/slots/duet/finish-move", headers=h)
    assert "not yet" in r.text  # nobody has called through the new address
    await whoami(rig, "/a/duet/mcp", await signin(rig, f"{ORIGIN}/a/duet/mcp"))
    r = await rig.private.post("/dashboard/oauth/slots/duet/finish-move", headers=h)
    assert r.status_code == 200 and "Finish move" not in r.text
    assert (
        await rig.hub.db.fetchone(
            "SELECT 1 FROM oauth_grants WHERE client_id=? AND slot=''", (CLAUDE,)
        )
        is None
    )
