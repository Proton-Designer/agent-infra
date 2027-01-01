# ruff: noqa: F811
"""TASK-242: `<role>@` goes to one available holder, by fixed rules; only Ayman gives roles; nothing is dropped or broadcast."""

from __future__ import annotations

import time
from typing import Any

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.db.util import now
from hub.delivery import hook_presence, quota
from hub.messages import roles
from hub.rooms.errors import HubError
from tests.delivery.conftest import hub  # noqa: F401

pytestmark = pytest.mark.asyncio
AYMAN = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "test")


@pytest.fixture
def on(hub, monkeypatch):
    monkeypatch.setattr(roles, "ON", True)
    quota.configure(80, 90)
    hub.app.state.settings.quota_aware = True
    return hub


async def team(hub, *names, role="reviewer"):
    tokens = {"boss": await hub.make("boss")}
    for n in names:
        tokens[n] = await hub.make(n)
        await roles.grant(hub.db, AYMAN, role, n)
    return tokens


async def send(hub, token, to="reviewer@", body="please review", **kw):
    return await hub.client.post(
        f"/v1/dm/{to}/messages", headers=hub.h(token), json={"body": body, **kw}
    )


async def usage(hub, agent, pct):
    now = time.time()
    await quota.record(
        hub.db,
        agent,
        quota.Reading(five_hour_pct=pct, five_hour_resets_at=now + 3600, captured_at=now),
    )


async def inbox(hub, token):
    r = await hub.client.get("/v1/inbox?limit=50", headers=hub.h(token))
    return r.json()["messages"]


async def routed(hub, rid_or_msg):
    return dict(
        await hub.db.fetchone(
            "SELECT * FROM role_messages WHERE id=? OR message_id=?", (rid_or_msg, rid_or_msg)
        )
    )


async def test_with_the_flag_off_a_role_address_is_refused_like_any_unknown_agent(hub):
    boss = await hub.make("boss")
    a, b = await send(hub, boss), await send(hub, boss, to="nobody-here")
    assert a.status_code == b.status_code == 404 and a.json().keys() == b.json().keys()
    assert await hub.db.fetchone("SELECT 1 FROM role_messages") is None
    assert (await hub.client.get("/v1/roles", headers=hub.h(hub.admin))).status_code == 404


async def test_one_eligible_holder_takes_it_and_the_choice_is_recorded(on):
    t = await team(on, "r-quota", "r-stale", "r-live")
    await usage(on, "r-quota", 95)
    await hook_presence.record(on.db, "r-live", "idle")
    await hook_presence.record(on.db, "r-stale", "working")
    async with on.db.write() as c:
        await c.execute(
            "UPDATE agent_beacons SET at='2000-01-01T00:00:00.000Z' WHERE agent_id='r-stale'"
        )
    r = (await send(on, t["boss"])).json()
    assert r["to"] == "r-live" and r["to_role"] == "reviewer@"
    assert [await inbox(on, t[n]) for n in ("r-quota", "r-stale")] == [[], []]
    [m] = await inbox(on, t["r-live"])
    assert m["to_role"] == "reviewer@" and m["from"]["id"] == "boss"
    assert m["trust"] == "untrusted_peer_content"
    got = await routed(on, r["id"])
    assert (got["agent_id"], got["reason"], got["state"], got["request"]) == (
        "r-live",
        "presence",
        "sent",
        None,
    )
    status = (await on.client.get(f"/v1/messages/{r['id']}/status", headers=on.h(t["boss"]))).json()
    assert status["to_role"] == "reviewer@"


async def test_then_the_least_loaded_and_then_in_turn(on):
    t = await team(on, "r-a", "r-b")
    first = (await send(on, t["boss"])).json()
    assert first["to"] == "r-a" and (await routed(on, first["id"]))["reason"] == "round_robin"
    second = (await send(on, t["boss"])).json()  # r-a now has one unread
    assert second["to"] == "r-b" and (await routed(on, second["id"]))["reason"] == "fewest_unread"
    top = second["seq"]
    for n in ("r-a", "r-b"):
        await on.client.post("/v1/inbox/read", headers=on.h(t[n]), json={"up_to_seq": top})
    assert (await send(on, t["boss"])).json()["to"] == "r-a"  # given something longest ago


async def test_a_sleeping_holder_comes_after_everybody_awake(on):
    t = await team(on, "r-a", "r-b")
    async with on.db.write() as c:
        await c.execute(
            "INSERT INTO asleep(agent_id, host, since) VALUES ('r-a', 'mini', ?)", (now(),)
        )
    for _ in range(2):  # though it then has more unread than the sleeper
        assert (await send(on, t["boss"])).json()["to"] == "r-b"


async def known(hub, role="reviewer"):
    """A role Ayman has given before and nobody holds now."""
    await hub.make(f"former-{role}")
    await roles.grant(hub.db, AYMAN, role, f"former-{role}")
    await roles.remove(hub.db, AYMAN, role, f"former-{role}")


async def test_no_holder_waits_is_never_dropped_and_goes_once_one_appears(on):
    boss = await on.make("boss")
    await known(on)
    r = (await send(on, boss, client_msg_id="once")).json()
    assert r["state"] == "queued_role" and r["note"].startswith("no reviewer@ available, queued")
    assert (await send(on, boss, client_msg_id="once")).json()["id"] == r["id"]
    assert await roles.sweep(on.db, on.app.state) == 0
    status = (await on.client.get(f"/v1/messages/{r['id']}/status", headers=on.h(boss))).json()
    assert status["state"] == "queued_role"
    other = await on.make("nosy")
    assert (
        await on.client.get(f"/v1/messages/{r['id']}/status", headers=on.h(other))
    ).status_code == 404
    token = await on.make("r-new")
    await roles.grant(on.db, AYMAN, "reviewer", "r-new")
    assert await roles.sweep(on.db, on.app.state) == 1
    assert await roles.sweep(on.db, on.app.state) == 0
    assert [m["content"] for m in await inbox(on, token)] == ["please review"]
    assert (await routed(on, r["id"]))["agent_id"] == "r-new"


async def test_only_ayman_gives_a_role_whatever_kind_of_agent_asks(on):
    for name, tier in (("local1", "local"), ("cloud1", "public"), ("ext1", "external")):
        token = await on.make(name, tier)
        for method in ("PUT", "DELETE"):
            r = await on.client.request(
                method, f"/v1/roles/reviewer/holders/{name}", headers=on.h(token)
            )
            assert r.status_code == 403, (name, method, r.text)
        for ctx in (AuthContext(name, "sdk_worker", tier, "permanent", None, sc.ALL_SCOPES, "t"),
                    AuthContext(name, "sdk_worker", "owner", "permanent", None, sc.ALL_SCOPES, "t")):  # fmt: skip
            with pytest.raises(HubError, match="only Ayman"):
                await roles.grant(on.db, ctx, "reviewer", name)
    r = await on.client.put("/v1/roles/reviewer/holders/local1", headers=on.h(on.admin))
    assert r.status_code == 200, r.text  # the fixture's admin token is Ayman's
    assert await on.db.fetchone("SELECT 1 FROM role_holders WHERE agent_id != 'local1'") is None


async def test_by_role_the_over_quota_holder_is_passed_over_by_id_it_is_held(on):
    t = await team(on, "r-a", "r-b")
    await usage(on, "r-a", 99)
    by_role = (await send(on, t["boss"], requires_ack=True, data={"urgent": True})).json()
    assert by_role["to"] == "r-b" and await quota.held(on.db, by_role["seq"]) == {}
    by_id = (await send(on, t["boss"], to="r-a", requires_ack=True, data={"urgent": True})).json()
    assert list(await quota.held(on.db, by_id["seq"])) == ["r-a"]
    await usage(on, "r-b", 99)  # now nobody can take it: it waits for the role, not for one agent
    assert (await send(on, t["boss"])).json()["state"] == "queued_role"


async def test_the_same_rules_as_a_dm_by_id_apply_before_anything_waits(on):
    t = await team(on, "r-a")
    refused: list[tuple[dict[str, Any], int]] = [
        ({"data": {"kind": "directive"}}, 422),
        ({"body": "  "}, 422),
        ({"thread_root": "x"}, 422),
    ]
    for bad, code in refused:
        assert (await send(on, t["boss"], **bad)).status_code == code, bad
    assert (await send(on, t["boss"], to="No Such Role@")).status_code == 422
    assert await on.db.fetchone("SELECT 1 FROM role_messages") is None
    public = await on.make("cloud1", "public")
    local_only = await on.make("lonely", "external")
    await roles.grant(on.db, AYMAN, "outside", "lonely")
    assert (await send(on, t["boss"], to="never-given@")).status_code == 422
    r = (await send(on, public, to="outside@")).json()
    assert (
        r["state"] == "queued_role" and await inbox(on, local_only) == []
    )  # the contact policy holds
    r = (await send(on, public)).json()
    assert (
        r["to_role"] == "reviewer@" and "to" not in r
    )  # who is there is not a cloud connector's to learn


async def test_a_queued_message_that_can_never_go_is_dead_and_its_sender_hears_it(on):
    boss = await on.make("boss")
    await known(on)
    r = (await send(on, boss, body="x")).json()
    await on.make("r-a")
    await roles.grant(on.db, AYMAN, "reviewer", "r-a")
    async with on.db.write() as c:
        await c.execute(
            "UPDATE role_messages SET request=json_set(request, '$.body', ?)", ("y" * 20000,)
        )
    assert await roles.sweep(on.db, on.app.state) == 0
    assert (await routed(on, r["id"]))["state"] == "dead"
    [note] = await inbox(on, boss)
    assert note["from"]["id"] == "system" and "was NOT sent" in note["content"]


def test_public_connectors_are_never_offered_list_roles():
    from hub.mcp import tools

    assert not tools.REGISTRY["list_roles"].public


async def test_the_compact_header_says_how_it_was_addressed(on):
    from hub.mcp import compact

    t = await team(on, "r-a")
    await send(on, t["boss"])
    [m] = await inbox(on, t["r-a"])
    assert " via-role:reviewer@ " in compact.render(m, "r-a").splitlines()[0]


async def test_a_directive_given_to_a_role_goes_to_one_holder_or_waits(on):
    from hub.teams import directives

    await known(on)
    waits = []
    assert await directives._resolve_assign(on.db, AYMAN, {"agent_ids": ["reviewer@"]}, waits) == (
        None,
        [],
    )
    assert waits == [("reviewer", None, "waiting")]
    # a holder that cannot be given work is passed over, not chosen and then refused
    await on.make("r-a", scopes=["hub:read", "hub:send", "hub:tasks"])
    await on.make("r-no-tasks", scopes=["hub:read", "hub:send"])
    for holder in ("r-no-tasks", "r-a"):
        await roles.grant(on.db, AYMAN, "reviewer", holder)
    routed = []
    got = await directives._resolve_assign(on.db, AYMAN, {"agent_ids": ["reviewer@"]}, routed)
    assert got == (None, [("r-a", None)]) and routed == [("reviewer", "r-a", "only_eligible")]
    assert await on.db.fetchone("SELECT 1 FROM audit_log WHERE action='role.assign'") is None
    await roles.took(on.db, AYMAN, routed[0])
    assert await on.db.fetchone("SELECT 1 FROM audit_log WHERE action='role.assign'")


async def _create(on, assign, ctx=AYMAN, title="review the release"):
    from hub.teams import directives

    return await directives.create_directive(
        on.db, on.app.state, ctx, title=title, definition_of_done="reviewed", assign=assign
    )


async def _holders(on, did):
    from hub.teams import delivery

    return list((await delivery.holders(on.db, did))[0])


async def _sent_directives(on, agent):
    return await on.db.fetchall(
        "SELECT message_id FROM goal_deliveries WHERE agent_id=? AND message_id IS NOT NULL",
        (agent,),
    )


async def test_a_directive_for_a_role_with_no_holder_waits_and_is_assigned_exactly_once(on):
    from hub.teams import delivery

    await known(on)
    d = await _create(on, {"agent_ids": ["reviewer@"]})
    assert d["assignees"] == [] and d["waiting_for"] == ["reviewer@"]
    assert [(w["directive_id"], w["why"]) for w in await delivery.needs_a_look(on.db)] == [
        (d["id"], "waiting for a holder of reviewer@")
    ]
    assert await roles.sweep(on.db, on.app.state) == 0  # still nobody
    for who in ("r-a", "r-b"):
        await on.make(who, scopes=["hub:read", "hub:send", "hub:tasks"])
        await roles.grant(on.db, AYMAN, "reviewer", who)
    assert await roles.sweep(on.db, on.app.state) == 1
    assert await roles.sweep(on.db, on.app.state) == 0  # once
    [chosen] = await _holders(on, d["id"])
    assert chosen in ("r-a", "r-b")
    assert len(await _sent_directives(on, chosen)) == 1
    other = "r-b" if chosen == "r-a" else "r-a"
    assert await _sent_directives(on, other) == []
    from hub.teams import directives

    now_ = await directives.get_directive(on.db, AYMAN, d["id"])
    assert now_["waiting_for"] == [] and [a["agent_id"] for a in now_["assignees"]] == [chosen]
    assert await on.db.fetchone(
        "SELECT 1 FROM audit_log WHERE action='role.assign' AND target=?", (chosen,)
    )


async def test_a_waiting_directive_is_dropped_when_it_ends_or_is_reassigned_and_keeps_its_place_when_paused(
    on,
):
    from hub.teams import directives

    await known(on)
    ids = {}
    for name in ("archived", "dropped", "reassigned", "paused"):
        ids[name] = (await _create(on, {"agent_ids": ["reviewer@"]}, title=name))["id"]
    await on.make("named", scopes=["hub:read", "hub:send", "hub:tasks"])
    await directives.archive_directive(on.db, on.app.state, AYMAN, ids["archived"])
    await directives.update_directive(on.db, on.app.state, AYMAN, ids["dropped"], status="dropped")
    await directives.assign_directive(
        on.db, on.app.state, AYMAN, ids["reassigned"], {"agent_ids": ["named"]}
    )
    await directives.update_directive(on.db, on.app.state, AYMAN, ids["paused"], status="paused")
    await on.make("r-a", scopes=["hub:read", "hub:send", "hub:tasks"])
    await roles.grant(on.db, AYMAN, "reviewer", "r-a")
    assert await roles.sweep(on.db, on.app.state) == 0
    assert await _holders(on, ids["reassigned"]) == ["named"]
    assert [await _holders(on, ids[k]) for k in ("archived", "dropped", "paused")] == [[], [], []]
    await directives.update_directive(on.db, on.app.state, AYMAN, ids["paused"], status="active")
    assert await roles.sweep(on.db, on.app.state) == 1 and await _holders(on, ids["paused"]) == [
        "r-a"
    ]


async def test_the_senders_cap_covers_waiting_directives_and_nothing_is_written_past_it(
    on, monkeypatch
):
    monkeypatch.setattr(roles, "MAX_QUEUED_PER_SENDER", 2)
    await known(on)
    for n in range(2):
        await _create(on, {"agent_ids": ["reviewer@"]}, title=f"d{n}")
    with pytest.raises(HubError) as no:
        await _create(on, {"agent_ids": ["reviewer@"]}, title="third")
    assert no.value.status_code == 429
    assert await on.db.fetchone("SELECT 1 FROM goals WHERE title='third'") is None
    with pytest.raises(HubError) as unknown:
        await _create(on, {"agent_ids": ["nobody-9@"]})
    assert unknown.value.status_code == 422


async def test_a_giver_who_lost_the_right_does_not_assign_later(on):
    from hub.auth.deps import AuthContext

    await known(on)
    await on.make("boss", scopes=["hub:read", "hub:send", "hub:tasks", "hub:teams"])
    boss = AuthContext(
        "boss",
        "sdk_worker",
        "local",
        "permanent",
        None,
        frozenset({"hub:read", "hub:send", "hub:teams"}),
        "t",
    )
    d = await _create(on, {"agent_ids": ["reviewer@"]}, ctx=boss)
    async with on.db.write() as c:
        await c.execute("UPDATE agents SET scopes=? WHERE id='boss'", ('["hub:read","hub:send"]',))
    await on.make("r-a", scopes=["hub:read", "hub:send", "hub:tasks"])
    await roles.grant(on.db, AYMAN, "reviewer", "r-a")
    assert await roles.sweep(on.db, on.app.state) == 0
    assert await _holders(on, d["id"]) == []
    row = await on.db.fetchone("SELECT state, reason FROM role_messages")
    assert row["state"] == "dead" and "403" in row["reason"]


async def test_the_agent_details_popup_gives_and_removes_a_role_for_ayman_only(on):
    from tests.console.test_console import HX, client, fake_probe, login

    on.app.state.console_probe = fake_probe()
    await on.make("r-a")
    c = await login(on)
    assert "Give role" in (await c.get("/dashboard/agents/r-a/drawer")).text
    url, form = "/dashboard/agents/r-a/roles", {"role": "reviewer@"}
    assert (await client(on.app).post(url, data=form, headers=HX)).status_code in (401, 403)
    assert (await c.post(url, data=form)).status_code == 403  # no HX header
    r = await c.post(url, data=form, headers=HX)
    assert r.status_code == 200 and "reviewer@</span>" in r.text
    assert await roles.roles_of(on.db, "r-a") == ["reviewer"]
    r = await c.post(url, data={"role": "reviewer", "remove": "1"}, headers=HX)
    assert r.status_code == 200 and await roles.roles_of(on.db, "r-a") == []
    r = await c.post(url, data={"role": "no spaces!"}, headers=HX)
    assert r.status_code == 200 and "role: 2-32" in r.text


async def test_waiting_rows_that_cannot_go_never_keep_a_sendable_one_from_its_turn(on, monkeypatch):
    """eng2 review M1: a made-up name is refused, and the sweep moves what cannot go to the back."""
    junk = await on.make("junk")
    await known(on, "empty")
    assert (await send(on, junk, to="nobody-1@")).status_code == 422
    monkeypatch.setattr(roles, "SWEEP_BATCH", 3)
    for _ in range(7):
        assert (await send(on, junk, to="empty@")).json()["state"] == "queued_role"
    boss = await on.make("boss")
    await known(on)
    real = (await send(on, boss)).json()
    token = await on.make("r-new")
    await roles.grant(on.db, AYMAN, "reviewer", "r-new")
    sent = sum([await roles.sweep(on.db, on.app.state) for _ in range(3)])
    assert sent == 1 and (await routed(on, real["id"]))["state"] == "sent"
    assert len(await inbox(on, token)) == 1


@pytest.mark.parametrize("change", ["scopes", "tier"])
async def test_a_waiting_message_goes_out_only_with_what_its_sender_may_still_do(on, change):
    boss = await on.make("boss")
    await known(on)
    r = (await send(on, boss)).json()
    async with on.db.write() as c:
        if change == "scopes":
            await c.execute("UPDATE agents SET scopes=? WHERE id='boss'", ('["hub:read"]',))
        else:  # now public: it may DM owner and local agents only
            await c.execute("UPDATE agents SET trust_tier='public' WHERE id='boss'")
    other = await on.make("r-ext", "external")
    await roles.grant(on.db, AYMAN, "reviewer", "r-ext")
    assert await roles.sweep(on.db, on.app.state) == 0 and await inbox(on, other) == []
    assert (await routed(on, r["id"]))["state"] == ("dead" if change == "scopes" else "queued")


async def test_a_role_send_takes_no_cc_and_an_empty_one_is_fine(on):
    """ROOM-ADDRESSING: REST passes every field along; roles.send has no cc."""
    t = await team(on, "rev1")
    assert (await send(on, t["boss"])).status_code == 201
    r = await send(on, t["boss"], cc=["rev1"])
    assert r.status_code == 422 and "cc" in r.text, r.text
