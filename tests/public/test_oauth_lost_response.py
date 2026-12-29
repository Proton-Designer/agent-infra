"""OAUTH-REFRESH-LOST-RESPONSE: a retried refresh is not theft; a real replay still is, and Ayman hears of it once."""

from hub.console import agents as console_agents
from hub.console import home
from hub.messages import system_posts
from tests.public.test_oauth import CLIENT, INIT, MCP_HDR, issued, rig

__all__ = ["rig"]


async def refresh(rig, token):
    return await rig.client.post(
        "/oauth/token",
        data={"grant_type": "refresh_token", "refresh_token": token, "client_id": CLIENT},
    )


async def status(rig, access):
    hdr = {"Authorization": f"Bearer {access}", **MCP_HDR}
    return (await rig.client.post("/mcp", json=INIT, headers=hdr)).status_code


async def lines(rig, room):
    return [
        r["body"]
        for r in await rig.hub.db.fetchall(
            "SELECT body FROM messages WHERE room_id=? AND kind='system'"
            " AND (body LIKE '%disconnected from the hub%') ORDER BY seq",
            (room,),
        )
    ]


async def card(rig):
    agent = (await rig.hub.db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    groups = await console_agents.agent_cards(
        rig.hub.db, console_agents.datetime.now(console_agents.UTC)
    )
    return next(
        c
        for d in groups["devices"]
        for k in ("agents", "sessions", "services")
        for c in d[k]
        if c["id"] == agent
    )


def labels(c):
    return [f["label"] for f in c["flags"]]


async def test_a_lost_response_gets_a_fresh_pair_and_only_the_unseen_one_dies(rig):
    first = await rig.tokens()
    lost = (await refresh(rig, first["refresh_token"])).json()
    again = await refresh(rig, first["refresh_token"])
    assert again.status_code == 200, again.text
    new = again.json()
    assert await status(rig, new["access_token"]) == 200
    assert await status(rig, lost["access_token"]) == 401
    assert await status(rig, first["access_token"]) == 200  # nothing else was touched
    assert (await refresh(rig, new["refresh_token"])).status_code == 200
    assert await lines(rig, system_posts.OWNER_ROOM) == []
    assert not any("Disconnected" in x for x in labels(await card(rig)))


async def test_a_response_lost_twice_is_still_only_a_retry(rig):
    first = await rig.tokens()
    for _ in range(3):
        r = await refresh(rig, first["refresh_token"])
        assert r.status_code == 200, r.text
    assert await status(rig, r.json()["access_token"]) == 200


async def test_the_discarded_token_presented_later_is_a_replay(rig):
    first = await rig.tokens()
    lost = (await refresh(rig, first["refresh_token"])).json()
    new = (await refresh(rig, first["refresh_token"])).json()
    assert (await refresh(rig, lost["refresh_token"])).status_code == 400
    assert await status(rig, new["access_token"]) == 401


async def test_a_replay_after_the_successor_was_used_revokes_and_alerts_once(rig):
    first = await rig.tokens()
    second = (await refresh(rig, first["refresh_token"])).json()
    third = (await refresh(rig, second["refresh_token"])).json()
    for token in (first["refresh_token"], first["refresh_token"], third["refresh_token"]):
        assert (await refresh(rig, token)).status_code == 400
    assert await status(rig, third["access_token"]) == 401
    [alert] = await lines(rig, system_posts.OWNER_ROOM)
    assert "Claude" in alert and "Reconnect the Agent Hub connector in claude.ai" in alert
    agent = (await rig.hub.db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    [shared] = await lines(rig, system_posts.OPS_ROOM)
    assert agent not in shared and "Claude" not in shared  # every agent reads #ops
    c = await card(rig)
    assert labels(c)[0] == "Disconnected: reconnect in Claude" and c["status"] == "offline"
    needs, _, _ = await home._needs_items(
        rig.hub.db, rig.hub.app.state, "ayman", console_agents.datetime.now(console_agents.UTC)
    )
    assert sum("disconnected from the hub" in n["title"] + n["summary"] for n in needs) == 1


async def test_a_used_access_token_alone_makes_the_reuse_a_replay(rig):
    first = await rig.tokens()
    second = (await refresh(rig, first["refresh_token"])).json()
    assert await status(rig, second["access_token"]) == 200  # the answer did arrive
    assert (await refresh(rig, first["refresh_token"])).status_code == 400
    assert await status(rig, second["access_token"]) == 401


async def test_a_dead_chain_replayed_cannot_end_the_connection_made_since(rig):
    first = await rig.tokens()
    second = (await refresh(rig, first["refresh_token"])).json()
    await refresh(rig, second["refresh_token"])
    assert (await refresh(rig, first["refresh_token"])).status_code == 400
    again = await rig.tokens()  # Ayman reconnects
    assert (await refresh(rig, first["refresh_token"])).status_code == 400
    assert await status(rig, again["access_token"]) == 200
    assert len(await lines(rig, system_posts.OWNER_ROOM)) == 1


async def test_code_reuse_stays_strict_even_when_nothing_from_it_was_used(rig):
    code = await issued(rig)
    first = (await rig.exchange(code)).json()
    assert (await rig.exchange(code)).status_code == 400
    assert await status(rig, first["access_token"]) == 401
    assert (await refresh(rig, first["refresh_token"])).status_code == 400
    assert len(await lines(rig, system_posts.OWNER_ROOM)) == 1


async def test_the_agents_page_never_reads_the_audit_log_and_the_sign_ins_once(rig):
    await rig.tokens()
    plan = [
        r["detail"]
        for r in await rig.hub.db.fetchall("EXPLAIN QUERY PLAN " + console_agents.CUT_OFF_SQL)
    ]
    assert not any("CORRELATED" in step for step in plan), plan
    assert not any("audit_log" in step for step in plan), plan
    assert sum(step.startswith("SCAN oauth_refresh") for step in plan) == 1, plan
