"""Investigator B, item 5. Each test states what SHOULD hold; a failure on main is a reproduction."""

import json

import pytest

from hub.auth.tokens import in_seconds
from hub.messages import system_posts
from hub.oauth import service, slots
from tests.public.test_oauth import CB, CLIENT, INIT, MCP_HDR, ORIGIN, rig

__all__ = ["rig"]


async def refresh(rig, token, client=CLIENT, **over):
    return await rig.client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": token, "client_id": client, **over},
    )


async def status(rig, access, path="/mcp"):
    hdr = {"Authorization": f"Bearer {access}", **MCP_HDR}
    return (await rig.client.post(path, json=INIT, headers=hdr)).status_code


async def alerts(rig):
    return [
        r["body"]
        for r in await rig.hub.db.fetchall(
            "SELECT body FROM messages WHERE room_id=? ORDER BY seq", (system_posts.OWNER_ROOM,)
        )
    ]


async def test_v1_two_workers_one_stale_copy_after_successor_used(rig):
    """Vendor backend with two workers/devices: worker A refreshes and uses the new pair; worker B still holds the old one."""
    first = await rig.tokens()
    a = (await refresh(rig, first["refresh_token"])).json()
    assert await status(rig, a["access_token"]) == 200
    r = await refresh(rig, first["refresh_token"])  # B, one second later
    print("worker B:", r.status_code, r.json())
    assert await status(rig, a["access_token"]) == 200, "worker A was cut off by B's stale copy"


async def test_v2_reuse_in_the_brain_chain_must_not_cut_the_hub_chain(rig):
    """Same connector identity, two resources (two connectors in the app): /mcp and /brain/mcp."""
    hub_ = await rig.tokens()
    rid, secret, _ = await rig.start(resource=f"{ORIGIN}/brain/mcp")
    await rig.approve(rid)
    brain = (await rig.exchange(await rig.code(rid, secret), resource=f"{ORIGIN}/brain/mcp")).json()
    b2 = (await refresh(rig, brain["refresh_token"])).json()
    await refresh(rig, b2["refresh_token"])
    assert (await refresh(rig, brain["refresh_token"])).status_code == 400  # a real replay on brain
    assert await status(rig, hub_["access_token"]) == 200, "hub connector died with the brain one"


async def test_v3_second_sign_in_same_agent_old_chain_reused(rig):
    """Second device / second account / reconnect: two live families for one agent. Reuse on the old one."""
    old = await rig.tokens()
    new = await rig.tokens()  # reconnected, or a second account: CIMD client id is the same
    o2 = (await refresh(rig, old["refresh_token"])).json()
    await refresh(rig, o2["refresh_token"])
    assert (await refresh(rig, old["refresh_token"])).status_code == 400
    assert await status(rig, new["access_token"]) == 200, "the newer sign-in died with the old one"


async def test_v4_client_revoked_old_token_itself_then_a_lagging_worker_presents_it(rig):
    """The app disconnects (RFC 7009 revoke), the owner reconnects, a lagging worker retries the revoked token."""
    old = await rig.tokens()
    await rig.client.post("/oauth/revoke", data={"token": old["refresh_token"]})
    new = await rig.tokens()
    assert (await refresh(rig, old["refresh_token"])).status_code == 400
    assert await status(rig, new["access_token"]) == 200, "a dead, politely revoked token cut the new one"


async def test_v5_finish_move_then_old_plain_connector_refreshes(rig):
    """Duet's shape: agent bound to a slot; the owner presses 'finish move'; the OLD plain connector is still enabled in the app
    and refreshes as usual with its (now revoked) token."""
    db = rig.hub.db
    plain = await rig.tokens()
    agent = (await db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    await slots.create(db, "ayman", "Duet", "claude_app", "duet")
    async with db.write() as c:
        await c.execute("UPDATE cloud_slots SET agent_id=? WHERE slug='duet'", (agent,))
    res = f"{ORIGIN}/a/duet/mcp"
    rid, secret, _ = await rig.start(resource=res)
    await rig.approve(rid)
    slot = (await rig.exchange(await rig.code(rid, secret), resource=res)).json()
    assert await status(rig, slot["access_token"], "/a/duet/mcp") == 200
    await slots.finish_move(db, "ayman", "duet")
    assert await status(rig, slot["access_token"], "/a/duet/mcp") == 200
    assert (await refresh(rig, plain["refresh_token"])).status_code == 400
    assert await status(rig, slot["access_token"], "/a/duet/mcp") == 200, "Duet's slot was cut"


async def test_v6_idle_expiry_is_told_to_the_owner(rig):
    """31 days without use (or Mini off): the refresh token is expired; the connector is dead for good."""
    t = await rig.tokens()
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE oauth_refresh SET expires_at=?", (in_seconds(-5),))
        await c.execute("UPDATE tokens SET expires_at=? WHERE audience IS NOT NULL", (in_seconds(-5),))
    assert (await refresh(rig, t["refresh_token"])).status_code == 400
    said = await alerts(rig)
    print("alerts:", said)
    assert any("disconnected" in a or "expired" in a for a in said), "dead connector, nobody told"


async def test_v7_code_exchange_lost_response_retry(rig):
    """First connect: the answer to the code exchange is lost, the app retries the same code (never used). Also what it does to
    another live sign-in of the same agent."""
    live = await rig.tokens()
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    await rig.exchange(code)  # answer lost
    r = await rig.exchange(code)
    print("retry of the code:", r.status_code, r.json())
    assert await status(rig, live["access_token"]) == 200, "an unrelated live sign-in was cut"


async def test_v8_reregistered_client_keeps_the_agent_and_its_personas(rig):
    """Gemini registers itself (RFC 7591). On reconnect it registers again: a new client_id."""
    db = rig.hub.db
    ids = []
    for _ in range(2):
        reg = await rig.client.post("/oauth/register", json={"client_name": "Gemini", "redirect_uris": [CB]})
        assert reg.status_code == 201, reg.text
        cid = reg.json()["client_id"]
        rid, secret, _ = await rig.start(client_id=cid)
        ids.append(await rig.approve(rid, kind="gemini"))
        if len(ids) == 1:
            from hub.agents import personas

            personas.configure(True)
            await personas.create(db, "ayman", "alfred", ids[0])
    from hub.agents import personas

    personas.configure(False)
    door = (await db.fetchone("SELECT door_id FROM personas WHERE agent_id='alfred'"))["door_id"]
    print("agents:", ids, "alfred's door:", door)
    assert ids[0] == ids[1] == door, "reconnect made a new agent; persona alfred is bound to the dead one"


async def test_v9_retry_after_hub_restart_mid_refresh(rig):
    """Commit done, answer lost by a restart; the client retries: must survive (the shipped fix). Repeated 3 times."""
    t = await rig.tokens()
    for _ in range(3):
        r = await refresh(rig, t["refresh_token"])
        assert r.status_code == 200
    assert await status(rig, r.json()["access_token"]) == 200


async def test_v10_two_parallel_refreshes(rig):
    """Two workers refresh in the same instant: both get 200; each then uses what it got."""
    import asyncio

    t = await rig.tokens()
    a, b = await asyncio.gather(refresh(rig, t["refresh_token"]), refresh(rig, t["refresh_token"]))
    print("parallel:", a.status_code, b.status_code)
    got = [x.json() for x in (a, b) if x.status_code == 200]
    first_use = [await status(rig, x["access_token"]) for x in got]
    second = [(await refresh(rig, x["refresh_token"])).status_code for x in got]
    alive = [await status(rig, x["access_token"]) for x in got]
    print("first use", first_use, "their next refresh", second, "alive after", alive)
    assert 200 in alive and max(second) == 200 and min(second) == 200, "the loser's next refresh ends the winner"


async def test_v11_registered_client_expires_after_a_year(rig):
    """A registered client row is fixed at 365 days, never extended by use; its removal also drops its secret check."""
    reg = await rig.client.post(
        "/oauth/register",
        json={"client_name": "Gemini", "redirect_uris": [CB], "token_endpoint_auth_method": "client_secret_post"},
    )
    cid, sec = reg.json()["client_id"], reg.json()["client_secret"]
    rid, secret, _ = await rig.start(client_id=cid)
    await rig.approve(rid, kind="gemini")
    t = (await rig.exchange(await rig.code(rid, secret), client_id=cid, client_secret=sec)).json()
    assert (await refresh(rig, t["refresh_token"], cid)).status_code == 401  # the secret is required
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE oauth_clients SET expires_at=? WHERE client_id=?", (in_seconds(-5), cid))
    await rig.client.post("/oauth/register", json={"client_name": "x", "redirect_uris": [CB]})  # prunes
    r = await refresh(rig, t["refresh_token"], cid)
    print("refresh with NO secret after the client row was pruned:", r.status_code)
    assert r.status_code == 401


async def test_v12_alert_is_sent_once_and_for_the_right_agent(rig):
    first = await rig.tokens()
    a = (await refresh(rig, first["refresh_token"])).json()
    await status(rig, a["access_token"])
    await refresh(rig, first["refresh_token"])
    said = [x for x in await alerts(rig) if "disconnected" in x]
    assert len(said) == 1, said
    # reconnected but the app never calls: does anything say so?
    await rig.tokens()
    n = await rig.hub.db.fetchone("SELECT COUNT(*) n FROM tokens WHERE audience IS NOT NULL AND revoked_at IS NULL AND last_used_at IS NULL")
    conns = await service.connections(rig.hub.db)
    print("live tokens never used:", n["n"], "| connections page:", json.dumps(conns[0], default=str)[:400])


async def test_v13_a_slot_address_survives_reregistration(rig):
    """The way out that exists today: the same re-registering client on /a/<slug>/mcp keeps one agent."""
    db = rig.hub.db
    await slots.create(db, "ayman", "Alfred", "gemini", "alfred-app")
    ids = []
    for _ in range(2):
        reg = await rig.client.post("/oauth/register", json={"client_name": "Gemini", "redirect_uris": [CB]})
        rid, _, _ = await rig.start(client_id=reg.json()["client_id"], resource=f"{ORIGIN}/a/alfred-app/mcp")
        ids.append(await rig.approve(rid, kind="gemini"))
    print("slot agents:", ids)
    assert ids[0] == ids[1]
