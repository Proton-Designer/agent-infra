"""Two requests with the same code, refresh token or approval at the SAME moment (tests/at_once.py)."""

import json

import httpx
import pytest

from hub.agents import service as agents
from hub.db.conn import Database
from hub.messages import system_posts
from hub.oauth import identity, service
from tests.at_once import at_once
from tests.public.test_oauth import CB, CLIENT, ORIGIN, VERIFIER, rig
from tests.public.test_oauth_lost_response import lines, refresh, status
from tests.public.test_shared_identity import hub, shape

__all__ = ["hub", "rig"]


async def replays(rig):
    rows = await rig.hub.db.fetchall("SELECT detail FROM audit_log WHERE action='oauth.replay'")
    return [json.loads(r["detail"])["reason"] for r in rows]


async def test_a_code_redeemed_twice_at_once_ends_what_it_created_and_nothing_else(rig):
    other = await rig.tokens()  # another sign-in of the same agent
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    got = await at_once(rig.hub.db, rig.exchange(code), rig.exchange(code))
    assert sorted(r.status_code for r in got) == [200, 400]
    pair = next(r.json() for r in got if r.status_code == 200)
    assert await status(rig, pair["access_token"]) == 401
    assert (await refresh(rig, pair["refresh_token"])).status_code == 400
    assert await replays(rig) == ["code_replay"]  # once
    assert await status(rig, other["access_token"]) == 200
    assert (await refresh(rig, other["refresh_token"])).status_code == 200


async def test_an_agents_only_sign_in_ended_that_way_is_told_once(rig):
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    got = await at_once(rig.hub.db, *(rig.exchange(code) for _ in range(4)))
    assert sorted(r.status_code for r in got) == [200, 400, 400, 400]
    assert await replays(rig) == ["code_replay"]
    assert len(await lines(rig, system_posts.OWNER_ROOM)) == 1


async def test_a_code_presented_with_the_wrong_verifier_beside_the_right_one_buys_nothing(rig):
    """As one after the other: the wrong one first uses it up, the wrong one second ends what it bought."""
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    got = await at_once(rig.hub.db, rig.exchange(code, code_verifier="x" * 43), rig.exchange(code))
    bought = [r.json()["access_token"] for r in got if r.status_code == 200]
    assert [await status(rig, a) for a in bought] == [401] * len(bought)
    assert await replays(rig) == ["code_replay"] * len(bought)
    assert len(await lines(rig, system_posts.OWNER_ROOM)) == len(bought)


async def test_a_code_redeemed_through_two_connections_to_the_database_is_a_replay_too(rig):
    rid, secret, _ = await rig.start()
    await rig.approve(rid)
    code = await rig.code(rid, secret)
    path = (await rig.hub.db.fetchone("PRAGMA database_list"))["file"]
    second = await Database.open(path)

    def redeem(db):
        return service.redeem_code(
            db, code=code, client_id=CLIENT, redirect_uri=CB, verifier=VERIFIER, resource=None, origin=ORIGIN
        )  # fmt: skip

    try:
        got = await at_once(rig.hub.db, redeem(rig.hub.db), redeem(second))
    finally:
        await second.close()
    assert sum(isinstance(r, service.OAuthError) for r in got) == 1, got
    pair = next(r for r in got if isinstance(r, dict))
    assert await status(rig, pair["access_token"]) == 401 and await replays(rig) == ["code_replay"]


async def apart(rig, got):
    """(the pair that is dead, the pair that works): the later one in line wins, whoever that was."""
    pairs = {await status(rig, r.json()["access_token"]): r.json() for r in got}
    assert set(pairs) == {401, 200}
    return pairs[401], pairs[200]


async def test_two_refreshes_with_one_token_at_once_leave_one_pair_that_works(rig):
    first = await rig.tokens()
    got = await at_once(
        rig.hub.db, refresh(rig, first["refresh_token"]), refresh(rig, first["refresh_token"])
    )
    assert [r.status_code for r in got] == [200, 200]
    _dead, live = await apart(rig, got)
    assert (await refresh(rig, live["refresh_token"])).status_code == 200  # the app goes on
    assert await lines(rig, system_posts.OWNER_ROOM) == [] and await replays(rig) == []


async def test_an_app_that_kept_the_pair_that_lost_is_cut_off_but_never_silently(rig):
    first = await rig.tokens()
    got = await at_once(
        rig.hub.db, refresh(rig, first["refresh_token"]), refresh(rig, first["refresh_token"])
    )
    dead, _live = await apart(rig, got)
    assert (await refresh(rig, dead["refresh_token"])).status_code == 400
    assert await replays(rig) == ["replay"]
    (line,) = await lines(rig, system_posts.OWNER_ROOM)
    assert "Reconnect the Agent Hub connector" in line


async def test_a_connection_revoked_beside_its_refresh_gets_no_new_pair(rig):
    first = await rig.tokens()
    agent = (await rig.hub.db.fetchone("SELECT agent_id FROM oauth_grants"))["agent_id"]
    got = await at_once(
        rig.hub.db,
        service.revoke_connection(rig.hub.db, "ayman", agent),
        refresh(rig, first["refresh_token"]),
    )
    # whichever came first: refused, or a pair that was given just before and is revoked with the rest
    assert isinstance(got[1], httpx.Response) and got[1].status_code in (200, 400)
    for table in ("tokens", "oauth_refresh"):
        live = await rig.hub.db.fetchall(
            f"SELECT 1 FROM {table} WHERE agent_id=? AND revoked_at IS NULL", (agent,)
        )
        assert live == [], (table, got[1].status_code)
    if got[1].status_code == 200:
        assert (await refresh(rig, got[1].json()["refresh_token"])).status_code == 400


@pytest.mark.parametrize("same_request", [True, False])
async def test_an_app_that_is_approved_twice_at_once_is_one_agent(rig, same_request):
    """A second press of Approve, or an app that asks for the hub and the Brain at the same moment."""
    rid, *_ = await rig.start()
    other = rid if same_request else (await rig.start(resource=f"{ORIGIN}/brain/mcp"))[0]
    assert (other == rid) is same_request
    got = await at_once(rig.hub.db, rig.approve(rid), rig.approve(other))
    made = [a["id"] for a in await agents.list_agents(rig.hub.db) if a["id"].startswith("oauth-")]
    assert len(made) == 1
    if same_request:
        assert made[0] in got and any(isinstance(r, service.OAuthError) for r in got)
    else:
        assert got == made * 2


async def test_a_connector_split_off_by_two_at_once_keeps_its_grant_and_its_tokens_together(hub):  # noqa: F811
    """Every refresh asks for the split: two at the same moment made two agents, one with the grant and one with the tokens."""
    client = "https://other.example/client"
    access = await shape(hub, client)
    got = await at_once(hub.db, identity.split_shared(hub.db), identity.split_shared(hub.db))
    assert sorted(len(r) for r in got) == [0, 1], got
    new = (await hub.db.fetchone("SELECT agent_id FROM oauth_grants WHERE slot=''"))["agent_id"]
    for table, id_ in (("oauth_refresh", f"r-{client}-"), ("tokens", access[client])):
        row = await hub.db.fetchone(f"SELECT agent_id FROM {table} WHERE id=?", (id_,))
        assert row["agent_id"] == new, table
