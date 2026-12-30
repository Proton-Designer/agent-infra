"""W2-1: top-level @mention loops in a group room (a pair, or a ring of any size) are one chain: the hop breaker and the pair
breaker hold them, for every kind of agent (local, SDK worker, cloud, external), and a person's post reopens it. Part of the
loop caps: only with HUB_COMMS_V2_PAIR_LIMIT set."""

from __future__ import annotations

from typing import Any, cast

import pytest

from hub.agents.service import create_permanent
from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.limits import manager
from hub.messages import service as messages
from hub.rooms.errors import HubError
from tests.hubtest import as_, hub
from tests.mcp.conftest import open_env, parse, with_env


@pytest.fixture(autouse=True)
def caps_on(monkeypatch):
    monkeypatch.setattr(
        manager, "PAIR_LIMIT", 20
    )  # above the hop limit: the hop breaker is what stops these


async def room(c, *members) -> str:
    r = await c.post(
        "/v1/rooms", json={"name": "g", "members": list(members)}, headers=as_("ayman")
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def post(c, rid, who, *mentions, **kw):
    return await c.post(
        f"/v1/rooms/{rid}/messages",
        json={"body": "x", "mentions": list(mentions), **kw},
        headers=as_(who),
    )


async def volley(c, rid, a, b, n=12):
    """a and b @mention each other, top level, n times: (hops accepted, how many were refused)."""
    hops, refused = [], 0
    for i in range(n):
        who, other = (a, b) if i % 2 == 0 else (b, a)
        r = await post(c, rid, who, other)
        if r.status_code == 201:
            hops.append(r.json()["hop"])
        else:
            assert r.status_code == 409, r.text
            refused += 1
    return hops, refused


@pytest.mark.parametrize(
    "a,b", [("alice", "bob"), ("carol", "dave"), ("alice", "pub"), ("alice", "spectre")]
)
async def test_mention_ping_pong_is_blocked_at_the_limit_for_every_kind(tmp_path, a, b):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, a, b)
        hops, refused = await volley(c, rid, a, b)
        assert hops == [0, 1, 2, 3, 4, 5] and refused == 6, (hops, refused)
        assert (await post(c, rid, a, b)).status_code == 409  # it stays shut, either way round
        assert (await post(c, rid, b, a)).status_code == 409
        # PAIR-LIMIT-PROGRESS D (Ayman, 2026-12-29): the chain is on a break of its own accord; he is told nothing
        assert not await db.fetchall("SELECT 1 FROM messages WHERE room_id='dm:ayman:system'")
        chain = await db.fetchall(
            "SELECT id, chain_id, caused_by FROM messages WHERE room_id=? AND sender_id != 'system' ORDER BY seq",
            (rid,),
        )
        assert {r["chain_id"] for r in chain} == {chain[0]["id"]}
        assert [r["caused_by"] for r in chain[1:]] == [
            r["id"] for r in chain[:-1]
        ]  # each answers the mention before it
        assert (await post(c, rid, "ayman", a)).status_code == 201  # a person reopens
        hops, _ = await volley(c, rid, a, b, 3)
        assert hops == [0, 1, 2], hops


async def test_the_pair_breaker_counts_mentions_too(tmp_path, monkeypatch):
    async with hub(tmp_path) as (c, db):
        monkeypatch.setattr(manager, "PAIR_LIMIT", 4)
        rid = await room(c, "alice", "bob")
        got = []
        for i in range(8):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            r = await post(c, rid, who, other)
            got.append(r.status_code if r.status_code == 201 else r.json()["detail"]["code"])
        assert got == [201] * 4 + ["pair_limit"] * 4, got


async def test_a_thread_cannot_be_used_to_start_the_count_again(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        hops = []
        for i in range(10):
            who, other = ("alice", "bob") if i % 2 == 0 else ("bob", "alice")
            # every other message opens a fresh thread under its own earlier post
            kw = {}
            if i % 3 == 2:
                top = await db.fetchone(
                    "SELECT id FROM messages WHERE room_id=? AND sender_id=? ORDER BY seq LIMIT 1",
                    (rid, who),
                )
                assert top is not None
                kw = {"thread_root": top["id"]}
            r = await post(c, rid, who, other, **kw)
            hops.append(r.json().get("hop") if r.status_code == 201 else "no")
        assert hops == [0, 1, 2, 3, 4, 5, "no", "no", "no", "no"], hops


async def test_unrelated_posts_stay_at_hop_zero_and_silence_ends_the_chain(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob", "carol")
        for _ in range(8):  # announcements and one-way mentions are not a loop
            assert (await post(c, rid, "alice")).json()["hop"] == 0
            assert (await post(c, rid, "alice", "bob")).json()["hop"] == 0
        assert (await post(c, rid, "carol", "bob")).json()["hop"] == 0  # bob never mentioned carol
        assert (await post(c, rid, "bob", "alice")).json()["hop"] == 1
        async with db.write() as conn:
            await conn.execute("UPDATE messages SET created_at='2026-01-01T00:00:00.000Z'")
        assert (await post(c, rid, "alice", "bob")).json()["hop"] == 0  # outside the idle window


@pytest.mark.parametrize(
    "ring", [("alice", "bob", "carol"), ("alice", "bob", "carol", "dave")], ids=["3", "4"]
)
async def test_a_ring_of_mentions_is_one_chain_and_is_stopped_at_the_limit(tmp_path, ring):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, *ring)
        got = []
        for i in range(12):
            who, nxt = ring[i % len(ring)], ring[(i + 1) % len(ring)]
            r = await post(c, rid, who, nxt)
            got.append(r.json()["hop"] if r.status_code == 201 else "no")
            if r.status_code != 201:
                assert r.status_code == 409, r.text
                break
        assert got == [0, 1, 2, 3, 4, 5, "no"], got
        for who in ring:  # whoever holds a turn in it, towards whoever: nobody carries it on
            for other in ring:
                if other != who:
                    assert (await post(c, rid, who, other)).status_code == 409, (who, other)
        assert (await post(c, rid, "ayman", ring[0])).status_code == 201
        assert (await post(c, rid, ring[0], ring[1])).json()["hop"] == 0


async def test_without_the_loop_caps_a_group_room_behaves_as_before(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 0)  # the default
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        hops, refused = await volley(c, rid, "alice", "bob")
        assert hops == [0] * 12 and refused == 0
        assert (
            await db.fetchone(
                "SELECT 1 FROM messages WHERE room_id=? AND caused_by IS NOT NULL", (rid,)
            )
            is None
        )


class Free:
    """No rate limit in the way: the loop breakers are what is under test."""

    async def guard_paused(self, *a):
        return None

    async def check_send(self, *a):
        return None

    async def peek_send(self, *a):
        return None


def who(agent: str) -> AuthContext:
    return AuthContext(
        agent,
        "claude_code",
        "local",
        "permanent",
        None,
        frozenset({"hub:read", "hub:send", "hub:tasks"}),
        "t",
    )


async def say(db, rid, sender, to, body="x", **kw):
    limits = cast(Any, Free())
    if kw.get("task") or kw.get("kind") == "task":  # CARD-TRUTH B6: a task needs a title
        kw.setdefault("data", {"task": {"title": body[:60]}})
    return await messages.send_message(
        db, who(sender), rid, body, mentions=[to], limits=limits, **kw
    )


async def test_fifty_rounds_of_a_lead_dispatching_to_three_engineers_all_pass(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob", "carol", "dave")  # alice leads
        for n in range(50):
            eng = ("bob", "carol", "dave")[n % 3]
            work = await say(db, rid, "alice", eng, f"task {n}", kind="task", task=True)
            assert work["hop"] == 0, n
            ack = await say(db, rid, eng, "alice", "on it")
            done = await say(db, rid, eng, "alice", "done, see the task", kind="status")
            assert max(ack["hop"], done["hop"]) < 6, (n, ack, done)


async def test_directive_and_report_messages_of_the_hub_start_and_close_their_chain(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        for n in range(20):
            ask = await say(
                db, rid, "alice", "bob", f"ask {n}", data={"kind": "ask"}, from_hub=True
            )
            rep = await say(
                db, rid, "bob", "alice", f"report {n}", data={"kind": "report"}, from_hub=True
            )
            assert (ask["hop"], rep["hop"]) == (0, 0), n


@pytest.mark.parametrize(
    "ring", [("alice", "bob", "carol"), ("alice", "bob", "carol", "dave")], ids=["3", "4"]
)
async def test_a_ring_of_chatter_is_still_stopped_after_real_work_in_the_room(tmp_path, ring):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, *ring)
        await say(db, rid, ring[0], ring[1], "task", kind="task", task=True)
        got = []
        with pytest.raises(HubError):
            for i in range(12):
                got.append(
                    (await say(db, rid, ring[i % len(ring)], ring[(i + 1) % len(ring)]))["hop"]
                )
        assert got == [0, 1, 2, 3, 4, 5], got


async def test_nobody_but_the_hub_can_claim_the_anchoring_kinds(tmp_path):
    async with hub(tmp_path) as (c, db):
        rid = await room(c, "alice", "bob")
        for kind in ("ask", "report", "decision", "event", "directive"):
            r = await post(c, rid, "alice", "bob", data={"kind": kind})
            assert r.status_code == 422, kind


async def _team(env):
    from hub.limits import Limits

    env.app.state.limits = Limits(
        agent_per_min=10**6, room_per_min=10**6, tool_calls_per_min=10**6, room_ops_per_min=10**6
    )
    await create_permanent(
        env.app.state.db,
        None,
        id="ayman",
        kind="human",
        tier="owner",
        scopes=sorted(sc.ALL_SCOPES),
        allow_owner=True,
    )
    for who in ("lead", "e1", "e2", "e3"):
        await env.agent(who)
    async with env.session("lead") as s:
        made = parse(
            await s.call_tool(
                "create_room", {"name": "work", "members": ["e1", "e2", "e3", "ayman"]}
            )
        )
    assert isinstance(made, dict), made
    return made["id"]


@with_env
async def test_over_the_mcp_tools_fifty_dispatch_and_report_rounds_pass_and_plain_rings_are_stopped(
    env,
):
    rid = await _team(env)
    async with (
        env.session("lead") as lead,
        env.session("e1") as e1,
        env.session("e2") as e2,
        env.session("e3") as e3,
    ):
        eng = {"e1": e1, "e2": e2, "e3": e3}
        for n in range(50):
            who = ("e1", "e2", "e3")[n % 3]
            work = parse(
                await lead.call_tool(
                    "post_task", {"room": rid, "title": f"t{n}", "spec": "do it", "mentions": [who]}
                )
            )
            assert "id" in work, (n, work)
            claimed = await eng[who].call_tool("claim_task", {"message_id": work["id"]})
            assert not claimed.is_error, (n, parse(claimed))
            done = await eng[who].call_tool(
                "update_task", {"message_id": work["id"], "task_state": "completed"}
            )
            assert not done.is_error, (n, parse(done))
            said = parse(
                await eng[who].call_tool(
                    "send", {"room": rid, "text": "done", "mentions": ["lead"]}
                )
            )
            assert said.get("hop") == 0, (n, said)  # even a plain "done" after it does not pile up
        # got the mention: the engineers are woken by a task meant for them
        got = parse(await e1.call_tool("read_inbox", {"mentions_only": True, "limit": 50}))
        assert any(m["kind"] == "task" for m in got["messages"])
        for ring in (("e1", "e2", "e3"), ("lead", "e1", "e2", "e3")):
            sessions = {"lead": lead, **eng}
            hops, stopped = [], False
            for i in range(14):
                a, b = ring[i % len(ring)], ring[(i + 1) % len(ring)]
                r = await sessions[a].call_tool("send", {"room": rid, "text": "x", "mentions": [b]})
                if r.is_error:
                    stopped = True
                    break
                hops.append(parse(r)["hop"])
            assert stopped and max(hops) == 5, (ring, hops)
            await _person_speaks(env, rid)  # reopened before the next ring


async def _person_speaks(env, rid):
    owner = AuthContext("ayman", "human", "owner", "permanent", None, frozenset(sc.ALL_SCOPES), "t")
    await messages.send_message(env.app.state.db, owner, rid, "go on", limits=cast(Any, Free()))


@with_env
async def test_a_task_thread_cannot_be_used_to_dodge_the_limit_and_a_finished_task_closes_its_chain(
    env,
):
    rid = await _team(env)
    async with env.session("lead") as lead, env.session("e1") as e1:
        work = parse(
            await lead.call_tool(
                "post_task", {"room": rid, "title": "t", "spec": "s", "mentions": ["e1"]}
            )
        )
        got, stopped = [], False
        for i in range(30):
            # one side always answers inside the task's thread, the other at the top level (eng2's probe)
            who, to, kw = (e1, "lead", {"reply_to": work["id"]}) if i % 2 == 0 else (lead, "e1", {})
            r = await who.call_tool("send", {"room": rid, "text": "x", "mentions": [to], **kw})
            if r.is_error:
                stopped = True
                break
            got.append(parse(r)["hop"])
        assert stopped and len(got) < 12, got

        await _person_speaks(env, rid)  # the stopped exchange stays shut until then
        other = parse(
            await lead.call_tool(
                "post_task", {"room": rid, "title": "u", "spec": "s", "mentions": ["e1"]}
            )
        )
        await e1.call_tool("claim_task", {"message_id": other["id"]})
        first = parse(
            await e1.call_tool(
                "send", {"room": rid, "text": "q", "mentions": ["lead"], "reply_to": other["id"]}
            )
        )
        assert isinstance(first, dict), first
        await e1.call_tool("update_task", {"message_id": other["id"], "task_state": "review"})
        # being mentioned in a finished task's thread continues nothing: the next plain message starts from zero
        later = parse(
            await lead.call_tool("send", {"room": rid, "text": "thanks", "mentions": ["e1"]})
        )
        assert isinstance(later, dict) and later["hop"] == 0, later


@pytest.mark.parametrize("where", ["dm", "thread"])
@pytest.mark.parametrize(
    "states", [("working", "input_required"), ("review", "working")], ids=["flip", "reopen"]
)
async def test_a_task_flip_loop_is_stopped_at_the_limit_with_every_flag_off(
    tmp_path, monkeypatch, where, states
):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 0)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with env.session("lead") as lead, env.session("e1") as e1:
            to = {"to_agent": "e1"} if where == "dm" else {"room": rid}
            work = parse(await lead.call_tool("post_task", {**to, "title": "t", "spec": "s"}))
            await e1.call_tool("claim_task", {"message_id": work["id"]})
            if states[0] == "review":
                await e1.call_tool(
                    "update_task", {"message_id": work["id"], "task_state": "working"}
                )
            hops, stopped = [], False
            for i in range(60):
                who, other = (e1, "lead") if i % 2 == 0 else (lead, "e1")
                kw = {"to_agent": other} if where == "dm" else {"room": rid, "reply_to": work["id"]}
                r = await who.call_tool("send", {"text": "x", **kw})
                if r.is_error:
                    stopped = True
                    break
                hops.append(parse(r)["hop"])
                # the assignee flips the task between every two messages
                await e1.call_tool(
                    "update_task", {"message_id": work["id"], "task_state": states[i % 2]}
                )
            assert stopped and len(hops) <= 6 and max(hops) == 5, (hops, stopped)


async def _hop(env, message_id: str) -> int:
    row = await env.app.state.db.fetchone("SELECT hop FROM messages WHERE id=?", (message_id,))
    return row["hop"]


@pytest.mark.parametrize(
    "gap", ["claims", "never-claims", "finishes", "twice-in-a-row"]
)  # W2-1b: whatever each side does between
async def test_two_agents_handing_new_tasks_at_each_other_are_stopped(tmp_path, monkeypatch, gap):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 20)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with env.session("lead") as lead, env.session("e1") as e1:
            sent, stopped = 0, False
            for i in range(80):
                who, other = (lead, "e1") if i % 2 == 0 else (e1, "lead")
                kw = {"room": rid, "title": f"t{i}", "spec": "s", "mentions": [other]}
                r = await who.call_tool("post_task", kw)
                if r.is_error:
                    stopped = True
                    break
                sent += 1
                taker = e1 if other == "e1" else lead
                if gap in ("claims", "finishes"):
                    await taker.call_tool("claim_task", {"message_id": parse(r)["id"]})
                if gap == "finishes":
                    await taker.call_tool(
                        "update_task", {"message_id": parse(r)["id"], "task_state": "completed"}
                    )
                if gap == "twice-in-a-row":
                    again = await who.call_tool("post_task", {**kw, "title": f"u{i}"})
                    if again.is_error:
                        stopped = True
                        break
                    sent += 1
            assert stopped and sent <= 45, (sent, stopped)  # the hop limit, 6 here


async def test_a_lead_hands_out_fifty_tasks_and_one_task_back_does_not_stop_it(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 20)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with env.session("lead") as lead, env.session("e1") as e1:
            for i in range(50):
                kw = {
                    "room": rid,
                    "title": f"t{i}",
                    "spec": "s",
                    "mentions": [("e1", "e2", "e3")[i % 3]],
                }
                r = await lead.call_tool("post_task", kw)
                assert not r.is_error, (i, parse(r))
            back = await e1.call_tool(
                "post_task", {"room": rid, "title": "for you", "spec": "s", "mentions": ["lead"]}
            )
            assert await _hop(env, parse(back)["id"]) == 1
            for i in range(50):
                kw = {"room": rid, "title": f"v{i}", "spec": "s", "mentions": ["e1"]}
                r = await lead.call_tool("post_task", kw)
                assert not r.is_error, (i, parse(r))


async def test_task_ping_pong_is_not_counted_with_the_pair_limit_off(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 0)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with env.session("lead") as lead, env.session("e1") as e1:
            for i in range(30):
                who, other = (lead, "e1") if i % 2 == 0 else (e1, "lead")
                r = await who.call_tool(
                    "post_task", {"room": rid, "title": f"t{i}", "spec": "s", "mentions": [other]}
                )
                assert not r.is_error and await _hop(env, parse(r)["id"]) == 0, (i, parse(r))


@pytest.mark.parametrize("ring", [("lead", "e1", "e2"), ("lead", "e1", "e2", "e3")], ids=["3", "4"])
@pytest.mark.parametrize("gap", ["claims", "never-claims", "finishes"])
async def test_a_ring_of_new_tasks_is_one_chain_and_stopped(tmp_path, monkeypatch, ring, gap):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 20)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with (
            env.session("lead") as lead,
            env.session("e1") as e1,
            env.session("e2") as e2,
            env.session("e3") as e3,
        ):
            by = {"lead": lead, "e1": e1, "e2": e2, "e3": e3}
            hops, stopped = [], False
            for i in range(60):
                who, other = ring[i % len(ring)], ring[(i + 1) % len(ring)]
                r = await by[who].call_tool(
                    "post_task", {"room": rid, "title": f"t{i}", "spec": "s", "mentions": [other]}
                )
                if r.is_error:
                    stopped = True
                    break
                hops.append(await _hop(env, parse(r)["id"]))
                if gap in ("claims", "finishes"):
                    await by[other].call_tool("claim_task", {"message_id": parse(r)["id"]})
                if gap == "finishes":
                    await by[other].call_tool(
                        "update_task", {"message_id": parse(r)["id"], "task_state": "completed"}
                    )
            assert stopped and max(hops) == 5 and len(hops) <= 5 + len(ring), (hops, stopped)


async def test_cross_handed_subtasks_do_not_pile_up_over_rounds(tmp_path, monkeypatch):
    """eng2: engineers handing subtasks to each other carried the depth from one round into the next (88 of 90)."""
    monkeypatch.setattr(manager, "PAIR_LIMIT", 20)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with (
            env.session("lead") as lead,
            env.session("e1") as e1,
            env.session("e2") as e2,
            env.session("e3") as e3,
        ):
            by = {"lead": lead, "e1": e1, "e2": e2, "e3": e3}

            async def hand(who, other, title):
                r = await by[who].call_tool(
                    "post_task", {"room": rid, "title": title, "spec": "s", "mentions": [other]}
                )
                assert not r.is_error, (title, who, other, parse(r))
                await by[other].call_tool("claim_task", {"message_id": parse(r)["id"]})
                return other, parse(r)["id"]

            made = 0
            for n in range(10):
                roots = [await hand("lead", e, f"r{n}{e}") for e in ("e1", "e2", "e3")]
                assert [await _hop(env, i) for _, i in roots] == [0, 0, 0]
                subs = [
                    await hand(a, b, f"s{n}{a}{b}")
                    for a in ("e1", "e2", "e3")
                    for b in ("e1", "e2", "e3")
                    if a != b
                ]
                made += len(roots) + len(subs)
                assert max([await _hop(env, i) for _, i in subs]) <= 3, n
                for who, task in subs[::-1] + roots:
                    done = await by[who].call_tool(
                        "update_task", {"message_id": task, "task_state": "completed"}
                    )
                    assert not done.is_error, parse(done)
            assert made == 90


@pytest.mark.parametrize("ring", [("lead", "e1"), ("lead", "e1", "e2")], ids=["2", "3"])
@pytest.mark.parametrize("hop_limit", [6, 30])
async def test_post_the_next_one_then_close_yours_is_still_a_loop(
    tmp_path, monkeypatch, ring, hop_limit
):
    """eng2: take a task, hand one on, THEN complete the one you were given: 80 of 80. Closing never erases lineage."""
    monkeypatch.setattr(manager, "PAIR_LIMIT", 20)
    monkeypatch.setattr(messages, "HOP_LIMIT", hop_limit)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with env.session("lead") as lead, env.session("e1") as e1, env.session("e2") as e2:
            by = {"lead": lead, "e1": e1, "e2": e2}
            held, sent, stopped = None, 0, False
            for i in range(80):
                who, other = ring[i % len(ring)], ring[(i + 1) % len(ring)]
                r = await by[who].call_tool(
                    "post_task", {"room": rid, "title": f"t{i}", "spec": "s", "mentions": [other]}
                )
                if r.is_error:
                    stopped = True
                    break
                sent += 1
                await by[other].call_tool("claim_task", {"message_id": parse(r)["id"]})
                if held:
                    await by[who].call_tool(
                        "update_task", {"message_id": held, "task_state": "completed"}
                    )
                held = parse(r)["id"]
            assert stopped and sent <= min(hop_limit, 21) + len(ring), (sent, stopped)


async def test_a_ring_through_unaddressed_tasks_and_claims_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "PAIR_LIMIT", 20)
    async with open_env(tmp_path) as env:
        rid = await _team(env)
        async with env.session("lead") as lead, env.session("e1") as e1:
            stopped = False
            for i in range(40):
                who, other = (lead, e1) if i % 2 == 0 else (e1, lead)
                r = await who.call_tool("post_task", {"room": rid, "title": f"t{i}", "spec": "s"})
                if r.is_error:
                    stopped = True
                    break
                await other.call_tool("claim_task", {"message_id": parse(r)["id"]})
            assert stopped and i <= 8, i
