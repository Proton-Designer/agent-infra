"""SEND-ONLY-FORWARD: a message to an address nobody reads is copied to its reader or said to be unread."""

import json
from pathlib import Path

import pytest

from hub.db import migrate
from hub.messages import forward
from tests.hubtest import as_, hub

OLD = "2026-01-01T00:00:00.000Z"


class Bell:
    def __init__(self):
        self.rung: list[tuple[str, int, list[str]]] = []

    async def publish(self, room, seq, agents):
        self.rung.append((room, seq, list(agents)))


@pytest.fixture
async def env(tmp_path):
    async with hub(tmp_path) as (client, db):
        bell = Bell()
        client._transport.app.state.notifier = bell  # type: ignore[attr-defined]
        async with db.write() as c:
            await c.execute("UPDATE agents SET created_at=?", (OLD,))
        yield client, db, bell


async def dm(c, who, to, body="hello", **kw):
    r = await c.post(f"/v1/dm/{to}/messages", json={"body": body, **kw}, headers=as_(who))
    assert r.status_code == 201, r.text
    return r.json()


async def rows(db, a, b):
    lo, hi = sorted((a, b))
    return await db.fetchall(
        "SELECT * FROM messages WHERE room_id=? ORDER BY seq", (f"dm:{lo}:{hi}",)
    )


async def history(c, who, room):
    r = await c.get(f"/v1/rooms/{room}/messages", headers=as_(who))
    assert r.status_code == 200, r.text
    return r.json()["messages"]


async def test_a_dm_is_copied_once_to_the_reader_and_rings_it(env):
    c, db, bell = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    sent = await dm(c, "alice", "carol", "the report", client_msg_id="k1")
    again = await dm(c, "alice", "carol", "the report", client_msg_id="k1")
    assert sent["delivery"]["state"] == "forwarded" and sent["delivery"]["forwarded_to"] == "dave"
    assert again["id"] == sent["id"] and not any(k.startswith("_") for k in sent)
    assert [m["id"] for m in await rows(db, "alice", "carol")] == [sent["id"]]  # as normal
    [copy] = await rows(db, "alice", "dave")
    assert copy["sender_id"] == "alice"
    assert copy["body"] == forward.LABEL.format(to="carol") + "\nthe report"
    assert json.loads(copy["data"])["forwarded"] == {"to": "carol", "message_id": sent["id"]}
    assert ("dm:alice:dave", copy["seq"], ["dave"]) in bell.rung
    [env_] = await history(c, "dave", "dm:alice:dave")
    assert env_["trust"] == "untrusted_peer_content"


async def test_ayman_keeps_his_authority_on_the_copy(env):
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    await dm(c, "ayman", "carol", "do it")
    [env_] = await history(c, "dave", "dm:ayman:dave")
    assert env_["trust"] == "owner_verified" and env_["from"]["id"] == "ayman"


async def test_a_mention_in_a_room_is_copied_too_and_one_copy_per_reader(env):
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    await forward.set_inbox(db, "ayman", "bob", "dave", False)
    r = await c.post(
        "/v1/rooms/room-general/messages",
        json={"body": "@carol @bob look", "mentions": ["carol", "bob"]},
        headers=as_("alice"),
    )
    assert r.status_code == 201, r.text
    assert len(await rows(db, "alice", "dave")) == 1
    assert r.json()["delivery"]["forwarded"] == [{"for": "carol", "to": "dave"}]
    r = await c.post(
        "/v1/rooms/room-general/messages",
        json={"body": "both", "mentions": ["carol", "dave"]},
        headers=as_("alice"),
    )
    assert len(await rows(db, "alice", "dave")) == 1  # dave was named: no second copy


async def test_an_address_nobody_reads_is_said_once_a_day(env):
    c, db, _ = env
    first = await dm(c, "alice", "carol")
    second = await dm(c, "alice", "carol")
    for sent in (first, second):
        assert sent["delivery"]["state"] == "unreachable"
        assert "never read" in sent["delivery"]["reason"]
    lines = [m for m in await rows(db, "alice", "carol") if m["sender_id"] == "system"]
    assert len(lines) == 1 and "Nobody reads carol" in lines[0]["body"]
    await dm(c, "bob", "carol")  # another sender hears it too
    assert len([m for m in await rows(db, "bob", "carol") if m["sender_id"] == "system"]) == 1


async def test_send_only_beats_a_wake(env):
    c, db, _ = env
    async with db.write() as w:
        await w.execute("UPDATE agents SET wake=? WHERE id='carol'", ('{"type":"ntfy"}',))
    assert (await dm(c, "alice", "carol"))["delivery"]["state"] != "unreachable"
    await forward.set_inbox(db, "ayman", "carol", None, True)
    assert (await dm(c, "alice", "carol"))["delivery"]["state"] == "unreachable"


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE agents SET wake='{\"type\":\"tmux\"}' WHERE id='carol'",
        "UPDATE members SET last_read_seq=1 WHERE agent_id='carol'",
        "UPDATE agents SET created_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id='carol'",
        "INSERT INTO presence(agent_id, status, connected) VALUES ('carol','idle',1)",
    ],
)
async def test_an_agent_that_reads_or_can_be_woken_is_left_alone(env, sql):
    c, db, _ = env
    async with db.write() as w:
        await w.execute(sql)
    sent = await dm(c, "alice", "carol")
    assert sent["delivery"]["state"] not in ("unreachable", "forwarded")
    assert len(await rows(db, "alice", "carol")) == 1


async def test_forwarding_opens_no_door_the_sender_does_not_have(env):
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "shy", False)  # shy: block_all
    sent = await dm(c, "alice", "carol")
    assert sent["delivery"]["state"] == "unreachable" and "shy" in sent["delivery"]["reason"]
    assert await rows(db, "alice", "shy") == []


async def test_the_reader_is_one_live_agent_that_reads_for_itself(env):
    _, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    for agent, to in (("alice", "alice"), ("alice", "nobody"), ("alice", "carol"), ("dave", "bob")):
        with pytest.raises(forward.ForwardError):
            await forward.set_inbox(db, "ayman", agent, to, False)
    with pytest.raises(forward.ForwardError):
        await forward.set_inbox(db, "ayman", "dave", None, True)
    await forward.set_inbox(db, "ayman", "carol", "", False)
    assert await forward.settings(db, "carol") == {"inbox_to": "", "send_only": False}


async def test_the_migration_points_jarvis_mini_at_its_worker_only_when_both_exist(env):
    _, db, _ = env
    sql = (Path(migrate.__file__).parent / "migrations/068_send_only_forward.sql").read_text()
    update = next(x for x in sql.split(";") if "UPDATE agents" in x)
    update = update[update.index("UPDATE") :]

    async def add(agent_id):
        async with db.write() as w:
            await w.execute(
                "INSERT INTO agents(id, kind, lifecycle, trust_tier, scopes, contact_policy, created_at)"
                " VALUES (?,'voice','permanent','local','[]','open',?)",
                (agent_id, OLD),
            )
            await w.execute(update)

    await add("jarvis-mini")
    assert (await forward.settings(db, "jarvis-mini"))["inbox_to"] == ""  # type: ignore[index]
    await add("jarvis-orch")
    assert (await forward.settings(db, "jarvis-mini"))["inbox_to"] == "jarvis-orch"  # type: ignore[index]


async def _say(c, who, body="x", **kw):
    r = await c.post("/v1/rooms/room-general/messages", json={"body": body, **kw}, headers=as_(who))
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.parametrize("part", ["started it", "replied in it"])
async def test_a_reply_in_its_thread_is_copied_to_its_reader(env, part):
    c, db, bell = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    root = await _say(c, "carol" if part == "started it" else "bob", "a question")
    if part == "replied in it":
        await _say(c, "carol", "me too", thread_root=root["id"])
    await _say(c, "alice", "the answer", thread_root=root["id"])
    [copy] = await rows(db, "alice", "dave")
    assert copy["body"].endswith("the answer")
    assert ("dm:alice:dave", copy["seq"], ["dave"]) in bell.rung


async def test_a_thread_reply_is_copied_once_and_not_to_a_reader_who_has_it(env):
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    root = await _say(c, "carol", "a question")
    await _say(c, "alice", "@carol the answer", thread_root=root["id"], mentions=["carol"])
    assert len(await rows(db, "alice", "dave")) == 1  # named and in its thread: one copy
    await _say(c, "dave", "I take this one", thread_root=root["id"])  # the reader joins the thread
    await _say(c, "alice", "thanks", thread_root=root["id"])
    assert len(await rows(db, "alice", "dave")) == 1
    assert await rows(db, "dave", "dave") == []


async def test_a_reply_in_somebody_elses_thread_is_not_copied(env):
    c, db, _ = env
    await forward.set_inbox(db, "ayman", "carol", "dave", False)
    root = await _say(c, "bob", "a question")
    await _say(c, "alice", "the answer", thread_root=root["id"])
    assert await rows(db, "alice", "dave") == []


SUPERVISOR = '["hub:read","hub:send","hub:teams","hub:directives","hub:provision"]'


async def test_a_machines_supervisor_that_calls_the_hub_all_day_is_still_nobody(env):
    c, db, _ = env
    async with db.write() as w:
        await w.execute("UPDATE agents SET scopes=? WHERE id='carol'", (SUPERVISOR,))
        await w.execute(
            "INSERT INTO presence(agent_id, status, connected, heartbeat_at) VALUES ('carol','idle',1,strftime('%Y-%m-%dT%H:%M:%fZ','now'))"
        )
    sent = await dm(c, "alice", "carol")
    assert sent["delivery"]["state"] == "unreachable" and "supervisor" in sent["delivery"]["reason"]


async def _join_late(c, db, who="carol"):
    """Into a room of a used hub: messages before it, and its cursor on the newest."""
    r = await c.post("/v1/rooms", json={"name": "late", "agent_ids": ["bob"]}, headers=as_("alice"))
    assert r.status_code == 201, r.text
    await c.post(f"/v1/rooms/{r.json()['id']}/messages", json={"body": "old"}, headers=as_("alice"))
    async with db.write() as w:
        await w.execute("UPDATE messages SET created_at='2026-01-02T00:00:00.000Z'")
    r2 = await c.post(f"/v1/rooms/{r.json()['id']}/members", json={"agent_ids": [who]}, headers=as_("alice"))  # fmt: skip
    assert r2.status_code in (200, 201), r2.text
    row = await db.fetchone("SELECT last_read_seq FROM members WHERE room_id=? AND agent_id=?", (r.json()["id"], who))  # fmt: skip
    assert row["last_read_seq"] > 0
    return r.json()["id"]


async def test_to_be_put_in_a_room_is_not_reading(env):
    c, db, _ = env
    room = await _join_late(c, db)
    await c.post(f"/v1/rooms/{room}/messages", json={"body": "new"}, headers=as_("alice"))
    assert (await dm(c, "alice", "carol"))["delivery"]["state"] == "unreachable"


async def test_whoever_ever_opened_a_room_reads(env):
    c, db, _ = env
    await _join_late(c, db)
    await history(c, "carol", "room-general")
    async with db.write() as w:  # long ago: no presence of it is left
        await w.execute("UPDATE presence SET heartbeat_at='2026-01-03T00:00:00.000Z', connected=0")
    assert (await dm(c, "alice", "carol")).get("delivery", {}).get("state") != "unreachable"


async def test_a_reader_from_before_it_was_recorded_still_counts(env):
    """Its receipts are gone after 30 days; its cursor stands on a message from after it joined."""
    c, db, _ = env
    room = await _join_late(c, db)
    await c.post(f"/v1/rooms/{room}/messages", json={"body": "new"}, headers=as_("alice"))
    async with db.write() as w:
        await w.execute(
            "UPDATE messages SET created_at='2099-01-01T00:00:00.000Z' WHERE body='new'"
        )
        await w.execute("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages) WHERE agent_id='carol' AND room_id=?", (room,))  # fmt: skip
        await w.execute("DELETE FROM receipt_events")
    assert await forward.has_read(db, "carol")
