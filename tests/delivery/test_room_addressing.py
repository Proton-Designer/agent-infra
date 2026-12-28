# ruff: noqa: F811
"""ROOM-ADDRESSING: untagged room posts and the off/shadow/on switch, cc, @everyone, and context by thread or task."""

import json

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.bridges.doorbell import DoorbellCore
from hub.delivery import ladder
from hub.delivery.inbox import fetch_inbox, peek_counts
from hub.limits import Limits
from hub.messages import service as messages
from hub.rooms.errors import HubError
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.delivery.test_ladder import E2, LEAD, items, ready
from tests.delivery.test_wake import rig  # noqa: F401  (rig is a fixture)

HOOK = {"type": "github_comment", "target": {"repo": "o/r", "pr": 1}, "min_interval_s": 60}


async def room(rig, *members: str, creator: str = "boss") -> str:  # noqa: F811
    rig.limits = Limits()
    for a in dict.fromkeys([creator, *members]):
        await rig.agent(a, HOOK if a != creator else None, tier="local")
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO rooms(id, name, kind, created_by, created_at) VALUES ('room-t','crew','group',?, '2026-01-01T00:00:00.000Z')",
            (creator,),
        )
        for a in dict.fromkeys([creator, *members]):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, role, notify, joined_at) VALUES ('room-t',?,'member','all','2026-01-01T00:00:00.000Z')",
                (a,),
            )
    return "room-t"


async def mode(rig, value: str) -> None:  # noqa: F811
    async with rig.hub.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at) VALUES ('room_addressing_mode',?, '2026-01-01T00:00:00.000Z')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (value,),
        )


def who(agent: str) -> AuthContext:
    return AuthContext(
        agent, "sdk_worker", "local", "permanent", None, frozenset(sc.ALL_SCOPES), "t"
    )


async def send(rig, sender: str, room_id: str = "room-t", **kw):  # noqa: F811
    return await messages.send_message(
        rig.hub.db, who(sender), room_id, "x", limits=rig.limits, **kw
    )


async def post(rig, sender: str, **kw):  # noqa: F811
    sent = await send(rig, sender, **kw)
    await rig.d.on_message(sent["seq"])
    return sent


async def rung(rig, agent: str) -> int:  # noqa: F811
    return len(await rig.log(agent))


async def inbox(rig, agent: str, mentions_only: bool) -> list[int]:  # noqa: F811
    got = await fetch_inbox(
        rig.hub.db, agent, since=0, room=None, mentions_only=mentions_only, limit=50
    )
    return [e["seq"] for e in got]


async def skips(rig) -> list[tuple[str, str]]:  # noqa: F811
    rows = await rig.hub.db.fetchall(
        "SELECT target, detail FROM audit_log WHERE action='room.would_skip' ORDER BY target"
    )
    return [(r["target"], json.loads(r["detail"])["via"]) for r in rows]


@pytest.mark.parametrize(
    "value,wakes,pushed", [(None, 1, True), ("off", 1, True), ("shadow", 1, True), ("on", 0, False)]
)
async def test_an_untagged_post_by_mode(rig, value, wakes, pushed):  # noqa: F811
    await room(rig, "ann")
    if value:
        await mode(rig, value)
    sent = await post(rig, "boss")
    assert await rung(rig, "ann") == wakes
    assert (sent["seq"] in await inbox(rig, "ann", True)) is pushed  # the channel push reads this
    assert sent["seq"] in await inbox(rig, "ann", False)  # always readable
    assert await skips(rig) == ([("ann", "wake")] if value in (None, "shadow") else [])


async def test_a_mention_and_a_thread_reply_ring_while_on(rig):  # noqa: F811
    await room(rig, "ann", "bob")
    await mode(rig, "on")
    root = await post(rig, "ann")
    reply = await post(rig, "boss", thread_root=root["id"])
    assert (await rung(rig, "ann"), await rung(rig, "bob")) == (1, 0)
    assert await inbox(rig, "ann", True) == [reply["seq"]]
    tagged = await post(rig, "boss", mentions=["bob"])
    assert await rung(rig, "bob") == 1 and tagged["seq"] in await inbox(rig, "bob", True)


@pytest.mark.parametrize("value", ["off", "shadow", "on"])
async def test_cc_is_never_rung_and_is_in_the_inbox(rig, value):  # noqa: F811
    await room(rig, "ann", "bob")
    await mode(rig, value)
    root = await post(rig, "ann", mentions=["bob"])
    before = await rung(rig, "ann")
    sent = await post(rig, "boss", cc=["ann"], mentions=["bob"], thread_root=root["id"])
    assert await rung(rig, "ann") == before  # not even as the thread's author
    assert sent["seq"] not in await inbox(rig, "ann", True)
    env = (await fetch_inbox(rig.hub.db, "ann", since=0, room=None, mentions_only=False, limit=50))[
        -1
    ]
    assert env["seq"] == sent["seq"] and env["cc"] == ["ann"]
    assert ("ann", "wake") not in await skips(rig)


async def test_a_mention_wins_over_cc(rig):  # noqa: F811
    await room(rig, "ann")
    await mode(rig, "on")
    sent = await post(rig, "boss", mentions=["ann"], cc=["ann"])
    assert await rung(rig, "ann") == 1 and sent["seq"] in await inbox(rig, "ann", True)
    assert (await rig.hub.db.fetchone("SELECT cc FROM messages WHERE seq=?", (sent["seq"],)))[
        "cc"
    ] is None


async def test_cc_must_be_in_the_room_and_a_dm_takes_neither(rig):  # noqa: F811
    await room(rig, "ann")
    await rig.agent("outsider", None, tier="local")
    with pytest.raises(HubError) as e:
        await post(rig, "boss", cc=["outsider"])
    assert e.value.status_code == 422
    dm = await rig.dm("boss", "ann")
    for kw in ({"cc": ["ann"]}, {"mentions": ["everyone"]}):
        with pytest.raises(HubError) as e:
            await send(rig, "boss", dm, **kw)
        assert e.value.status_code == 422


@pytest.mark.parametrize("word", ["everyone", "@everyone"])
async def test_everyone_rings_all_but_the_sender_and_the_muted(rig, word):  # noqa: F811
    await room(rig, "ann", "bob", "mute")
    async with rig.hub.db.write() as c:
        await c.execute("UPDATE members SET notify='none' WHERE agent_id='mute'")
    await mode(rig, "on")
    sent = await post(rig, "boss", mentions=[word])
    assert [await rung(rig, a) for a in ("ann", "bob", "mute")] == [1, 1, 0]
    row = await rig.hub.db.fetchone(
        "SELECT mentions, everyone FROM messages WHERE seq=?", (sent["seq"],)
    )
    assert sorted(json.loads(row["mentions"])) == ["ann", "bob"] and row["everyone"] == 1


async def test_everyone_is_the_leads_or_the_owners(rig):  # noqa: F811
    await room(rig, "ann")
    with pytest.raises(HubError) as e:
        await post(rig, "ann", mentions=["everyone"])
    assert e.value.status_code == 403 and "cc" in str(e.value.detail)


async def test_everyone_is_limited_per_hour(rig):  # noqa: F811
    await room(rig, "ann")
    for _ in range(3):
        await post(rig, "boss", mentions=["everyone"])
    with pytest.raises(HubError) as e:
        await post(rig, "boss", mentions=["everyone"])
    assert e.value.status_code == 429 and "cc" in str(e.value.detail)


async def test_history_by_thread_and_by_task(rig):  # noqa: F811
    await room(rig, "ann")
    card = await post(rig, "boss", kind="task", task=True, data={"task": {"title": "t"}})
    await post(rig, "boss")
    reply = await post(rig, "ann", thread_root=card["id"])
    named = await post(rig, "boss", data={"task_id": card["id"]})
    ctx = who("ann")
    by_thread = await messages.history(rig.hub.db, ctx, None, thread=reply["id"])
    assert [m["seq"] for m in by_thread["messages"]] == [card["seq"], reply["seq"]]
    by_task = await messages.history(rig.hub.db, ctx, "crew", task=card["id"])
    assert [m["seq"] for m in by_task["messages"]] == [card["seq"], reply["seq"], named["seq"]]
    await rig.agent("outsider", None, tier="local")
    with pytest.raises(HubError) as e:
        await messages.history(rig.hub.db, who("outsider"), None, thread=card["id"])
    assert e.value.status_code == 404


async def copy_to(hub, seq: int, agent: str) -> None:
    async with hub.db.write() as c:
        await c.execute("UPDATE messages SET cc=? WHERE seq=?", (json.dumps([agent]), seq))


async def test_a_copy_never_climbs_the_ladder_even_from_the_owner_or_in_my_thread(hub):
    base = await ready(hub)
    crew = (await hub.db.fetchone("SELECT room_id FROM teams WHERE id='kg2'"))["room_id"]
    root_id, _ = await add_message(hub, E2, room=crew)
    await ladder.sweep(hub.db, base)
    _, owners = await add_message(hub, "ayman", room=crew)
    _, reply = await add_message(hub, LEAD, room=crew)
    async with hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET caused_by=?, thread_root=? WHERE seq=?", (root_id, root_id, reply)
        )
    for seq in (owners, reply):
        await copy_to(hub, seq, E2)
    await ladder.sweep(hub.db, base)
    assert not [k for k in await items(hub) if k[0] == E2]
    assert (await peek_counts(hub.db, E2))["for_me"] == 0


@pytest.mark.parametrize("value", ["off", "shadow", "on"])
async def test_the_bridge_doorbell_does_not_ring_a_copy(rig, value):  # noqa: F811
    await room(rig, "ann")
    await mode(rig, value)
    bell = DoorbellCore(rig.hub.db, rig.limits)
    bell.agent_id = "ann"
    plain, copied = await post(rig, "boss"), await post(rig, "boss", cc=["ann"])
    assert (await bell._triage(plain["seq"]) is not None) is (value != "on")
    assert await bell._triage(copied["seq"]) is None
