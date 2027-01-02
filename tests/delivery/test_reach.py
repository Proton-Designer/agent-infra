"""Item 32 B: one word per agent, rings | reads when opened | gone, from what the hub already holds; the sender is told it at once."""

from __future__ import annotations

import json

import pytest

from hub.agents import reach
from tests.delivery.test_queued import WORK, dm, iso, presence

pytestmark = pytest.mark.asyncio


async def agent(h, aid: str, kind: str, wake: str | None = None, seen: float = -3600) -> str:
    token = await h.make(aid, scopes=WORK)
    await sql(
        h,
        "UPDATE agents SET kind=?, wake=? WHERE id=?",
        (kind, json.dumps({"type": wake}) if wake else None, aid),
    )
    await presence(h, aid, "idle", connected=0, seen=seen)
    return token


async def sql(h, statement: str, args: tuple = ()) -> None:
    async with h.db.write() as c:
        await c.execute(statement, args)


async def team(
    h, tid: str, status: str, members: dict[str, str | None], reported: float = -5
) -> None:
    """members: {id: what its host last saw (idle, busy, down), None = never reported}"""
    await sql(
        h,
        "INSERT INTO teams(id, name, host, status, created_at, updated_at) VALUES (?,?,?,?,?,?)",
        (tid, tid.upper(), "mini", status, iso(-9000), iso(-9000)),
    )
    for aid, state in members.items():
        await sql(
            h,
            "INSERT INTO team_members(team_id, agent_id, role_title, model, added_at) VALUES (?,?,?,?,?)",
            (tid, aid, "Engineer", "sonnet", iso(-9000)),
        )
        if state:
            await sql(
                h,
                "INSERT INTO team_member_state(team_id, agent_id, state, identity, reported_at) VALUES (?,?,?,?,?)",
                (tid, aid, state, None if state == "down" else "ok", iso(reported)),
            )


async def rang(h, aid: str, wtype: str, at: float, ok: int = 1, error: str | None = None) -> None:
    await sql(
        h,
        "INSERT INTO wake_log(agent_id, type, reason, at, ok, error) VALUES (?,?,?,?,?,?)",
        (aid, wtype, "dm", iso(at), ok, error),
    )


async def read(h, aid: str, at: float) -> None:
    await sql(
        h,
        "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at) VALUES ('r', ?, 'read', 1, ?)",
        (aid, iso(at)),
    )


async def word(h, aid: str) -> str | None:
    return (await reach.one(h.db, aid)).word


async def test_a_members_word_follows_its_team_and_what_the_host_sees(hub) -> None:
    for aid in ("up", "down", "restarting", "old", "far", "held"):
        await agent(hub, aid, "claude_code", "tmux", seen=-30 if aid == "restarting" else -3600)
    await team(hub, "run", "running", {"up": "idle", "down": "down", "restarting": "down"})
    await team(hub, "shut", "stopped", {"old": "down"})
    await team(hub, "away", "running", {"far": "idle"}, reported=-600)
    await team(hub, "wait", "paused", {"held": "idle"})
    assert await word(hub, "up") == reach.RINGS
    gone = await reach.one(hub.db, "down")
    assert gone.word == reach.GONE and "window is no longer there" in gone.note
    assert await word(hub, "restarting") == reach.OPENED  # heard a moment ago: not given up on
    old = await reach.one(hub.db, "old")
    assert old.word == reach.GONE and "SHUT is stopped" in old.note
    assert await word(hub, "far") == reach.OPENED
    assert await word(hub, "held") == reach.OPENED
    await sql(hub, "UPDATE team_members SET removed_at=? WHERE agent_id='up'", (iso(-60),))
    assert await word(hub, "up") == reach.GONE


async def test_a_chat_rings_only_when_a_doorbell_was_answered(hub) -> None:
    await agent(hub, "plain", "claude_app", seen=-10)  # it made a call just now: that rings nothing
    for aid in ("answers", "silent", "fresh"):
        await agent(hub, aid, "claude_app", "github_comment")
    await rang(hub, "answers", "github_comment", -4000)
    await read(hub, "answers", -3990)
    await rang(hub, "silent", "github_comment", -4000)
    await read(hub, "silent", -100)  # read much later: Ayman opened it, the doorbell did not
    assert await word(hub, "answers") == reach.RINGS
    assert await word(hub, "silent") == reach.OPENED
    assert await word(hub, "fresh") == reach.OPENED  # a doorbell never tried is not proven
    await rang(hub, "answers", "github_comment", -60)  # still on its way: the one before it decides
    assert await word(hub, "answers") == reach.RINGS
    said = await reach.one(hub.db, "plain")
    assert said.word == reach.OPENED and reach.WAKE_LINE in said.note and "plain" in said.note


async def test_a_session_on_its_own_and_a_service(hub) -> None:
    await agent(hub, "window", "claude_code", "tmux")
    await agent(hub, "closed", "claude_code", "tmux")
    await rang(hub, "closed", "tmux", -300, ok=0, error="unknown_session")
    await agent(hub, "deaf", "claude_code")
    await agent(hub, "svc", "sdk_worker", seen=0)
    await agent(hub, "team-provisioner-mini", "claude_code", seen=0)
    await sql(
        hub,
        """UPDATE agents SET scopes='["hub:provision","hub:read"]' WHERE id IN ('window','team-provisioner-mini')""",
    )
    assert await word(hub, "team-provisioner-mini") is None
    assert await word(hub, "window") == reach.RINGS
    assert await word(hub, "closed") == reach.GONE
    assert await word(hub, "deaf") == reach.OPENED
    assert await word(hub, "svc") is None
    await sql(hub, "UPDATE agents SET revoked_at=? WHERE id='deaf'", (iso(-1),))
    assert await word(hub, "deaf") == reach.GONE
    assert "deaf" not in await reach.many(hub.db)


async def test_a_bridged_agent_rings_when_it_answered_what_was_sent_to_it(hub) -> None:
    boss = await hub.make("boss", scopes=WORK)
    await agent(hub, "slack", "spectre")
    first = await reach.one(hub.db, "slack")
    assert first.word == reach.OPENED and "Slack bridge" in first.note
    sent = await dm(hub, boss, "slack")  # on its way: nothing to judge yet
    assert await word(hub, "slack") == reach.OPENED
    await sql(hub, "UPDATE messages SET created_at=? WHERE id=?", (iso(-4000), sent["id"]))
    assert await word(hub, "slack") == reach.OPENED  # not answered in time
    row = await hub.db.fetchone("SELECT room_id FROM messages WHERE id=?", (sent["id"],))
    await sql(
        hub,
        "INSERT INTO messages(id, room_id, sender_id, kind, body, created_at) VALUES ('reply1',?,'slack','text','ok',?)",
        (row["room_id"], iso(-3990)),
    )
    assert await word(hub, "slack") == reach.RINGS


async def test_the_sender_is_told_at_once_with_the_sentence_that_wakes_a_chat(hub) -> None:
    boss = await hub.make("boss", scopes=[*WORK, "hub:rooms"])
    await agent(hub, "chat", "claude_app", seen=-10)
    sent = (await dm(hub, boss, "chat"))["delivery"]
    assert sent["reach"] == "reads when opened"
    assert 'Ayman opens chat and says "Check your hub inbox"' in sent["note"]
    await agent(hub, "dead", "claude_code", "tmux")
    await team(hub, "shut", "stopped", {"dead": "down"})
    gone = (await dm(hub, boss, "dead"))["delivery"]
    assert gone["reach"] == "gone" and gone["note"].startswith("gone: its team SHUT is stopped")
    await agent(hub, "here", "claude_code", "tmux", seen=0)
    there = (await dm(hub, boss, "here"))["delivery"]
    assert there["reach"] == "rings" and "note" not in there
    room = await hub.client.post(
        "/v1/rooms", json={"name": "both", "members": ["chat", "here"]}, headers=hub.h(boss)
    )
    assert room.status_code == 201, room.text
    got = await hub.client.post(
        "/v1/rooms/both/messages",
        json={"body": "look", "mentions": ["chat", "here"]},
        headers=hub.h(boss),
    )
    assert got.status_code == 201, got.text
    each = {r["agent"]: r["reach"] for r in got.json()["delivery"]["recipients"]}
    assert each == {"chat": "reads when opened", "here": "rings"}
