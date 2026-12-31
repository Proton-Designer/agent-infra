"""NIGHT-8 (item 14): a cloud start keeps its session, the next ring goes into it, and no start goes past the limits. A fake
trigger; no cloud session is started."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx

from hub.limits.manager import Limits
from hub.rules import service as rules
from hub.teams import cloud
from tests.delivery.conftest import hub  # noqa: F401
from tests.delivery.test_quiet_wakes import quiet
from tests.delivery.test_wake import ROUTINE_URL, rig  # noqa: F401

SID = "session_01HJKLMNOPQRSTUVWXYZ"


async def saved_task(rig, agent: str, posts: list) -> None:  # noqa: F811
    def handler(req):
        posts.append(json.loads(req.content))
        return httpx.Response(200, json={"type": "routine_fire", "claude_code_session_id": SID})

    rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rig.d._secret = lambda item: "sk-ant-oat01-TOKEN"
    await rig.agent(
        agent, {"type": "routine", "target": {"url": ROUTINE_URL, "token_item": "routine-tok"}}
    )


async def test_a_start_keeps_the_session_and_the_next_ring_goes_into_it(rig):  # noqa: F811
    posts: list = []
    await saved_task(rig, "rt", posts)
    await cloud.set_enabled(rig.d.db, True, "ayman")
    sent_to_node: list = []

    async def emit(kind, data, to):
        sent_to_node.append((kind, data, to))

    rig.d.notifier.emit = emit
    rig.d.notifier.is_listening = lambda a: a == "node-mini"
    room = await rig.dm("sender", "rt")
    await rig.say("sender", room)
    assert len(posts) == 1 and [s["id"] for s in await cloud.live(rig.d.db, rig.clock())] == [SID]
    rig.clock.advance(600)
    await rig.say("sender", room)
    await rig.d.tick()
    assert len(posts) == 1  # no second session
    ((_, data, to),) = [x for x in sent_to_node if x[0] == "wake_request"]
    assert (data["action"], data["target"], to) == (
        "cloud_session",
        {"session_id": SID},
        ["node-mini"],
    )


async def test_twenty_starts_asked_for_never_pass_the_caps(rig):  # noqa: F811
    db, now = rig.d.db, rig.clock()
    started = 0
    for n in range(20):
        if not await cloud.may_start(db, now):
            await cloud.record_start(db, f"a{n}", {"claude_code_session_id": SID}, now)
            started += 1
    assert started == cloud.LIVE_MAX and await cloud.may_start(db, now) == "cloud_cap"
    later = now + timedelta(seconds=cloud.SILENT_S + 1)
    assert await cloud.may_start(db, later) == ""  # silent ones no longer count
    for _ in range(cloud.HOUR_MAX):
        await cloud.record_start(db, "same", {}, later)
    assert await cloud.may_start(db, later) == "cloud_rate"
    async with db.write() as c:
        await c.execute(
            "INSERT INTO plan_state(account, state, changed_at) VALUES ('main','CONSERVE','t')"
        )
    assert await cloud.may_start(db, later + timedelta(hours=3)) == "cloud_conserve"


async def test_with_the_switch_off_a_card_is_not_started(rig):  # noqa: F811
    posts: list = []
    await saved_task(rig, "rt", posts)
    assert await cloud.start_card(rig.d.db, rig.d, "c1", "abcdef1", rig.clock()) == "cloud_off"
    assert not posts


async def test_an_agent_that_is_to_be_left_alone_is_not_started_in_the_cloud(rig):  # noqa: F811
    posts: list = []
    await saved_task(rig, "rt", posts)
    rule = await quiet(rig.d.db, "rt")
    assert (await rig.d.fire_cloud("rt", "card c1 at commit abcdef1")).error == "quiet_rule"
    assert not posts
    await rules.delete_rule(rig.d.db, "ayman", rule)
    assert (await rig.d.fire_cloud("rt", "card c1 at commit abcdef1")).ok and len(posts) == 1


async def card(rig, agent: str) -> str:  # noqa: F811
    await rig.agent("helper", {"type": "none"})  # the card's message rings nobody
    seq = await rig.say("sender", await rig.dm("sender", "helper"))
    row = await rig.d.db.fetchone("SELECT id FROM messages ORDER BY seq DESC LIMIT 1")
    assert row is not None, seq
    async with rig.d.db.write() as c:
        await c.execute(
            "INSERT INTO tasks(message_id, state, assignee_id, updated_at) VALUES (?,'submitted',?,'t')",
            (row["id"], agent),
        )
    return row["id"]


async def test_a_paused_hub_starts_nothing_and_two_at_once_start_one(rig):  # noqa: F811
    posts: list = []
    await saved_task(rig, "rt", posts)
    task = await card(rig, "rt")
    await cloud.set_enabled(rig.d.db, True, "ayman")

    async def start() -> str:
        return await cloud.start_card(rig.d.db, rig.d, task, "abcdef1", rig.clock())

    await Limits.set_paused(rig.d.db, "ayman", True)
    assert await start() == "hub_paused" and not posts
    await Limits.set_paused(rig.d.db, "ayman", False)
    assert sorted(await asyncio.gather(start(), start())) == ["", "already_started"]
    assert len(posts) == 1


async def test_a_ring_the_limit_refused_is_kept_until_a_session_has_ended(rig):  # noqa: F811
    posts: list = []
    await saved_task(rig, "rt", posts)
    for n in range(cloud.LIVE_MAX):
        await cloud.record_start(rig.d.db, f"a{n}", {"claude_code_session_id": SID}, rig.clock())
    await rig.say("sender", await rig.dm("sender", "rt"))
    await rig.d.tick()
    assert not posts
    rig.clock.advance(cloud.SILENT_S + cloud.TRY_AGAIN_S)
    for _ in range(3):
        await rig.d.tick()
    assert len(posts) == 1
