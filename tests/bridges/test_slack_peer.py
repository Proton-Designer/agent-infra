"""SLACK-PEER: the bridged app is the peer (its app id survives a reinstall), a drop is never silent, what was dropped is looked at again
once, and the peer's identical reply twice in one thread is one reply."""

from __future__ import annotations

import json

from tests.bridges.test_slack_bridge import (
    AYMAN,
    PEER,
    SlackBridge,
    audits,
    get_limits,
    ring,
    setup,
    spectre_messages,
)

APP = "A0AB2JKV29L"
OLD = {"bot_id": "B0CLV4JF9UG", "app_id": APP}  # the peer as it was (user PEER)
NEW_USER, NEW_BOT = "U0CKVC762UV", "B0CKUG85RKM"
NEW = {"bot_id": NEW_BOT, "app_id": APP}  # the reinstalled app: same app, new bot user and bot id


async def parent_of(hub, mid: str) -> str:
    return (await hub.db.fetchone("SELECT slack_ts FROM slack_out WHERE hub_message_id=?", (mid,)))[
        "slack_ts"
    ]


async def ops_lines(hub) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT json_extract(data,'$.alert') AS a FROM messages WHERE room_id='room-ops' AND kind='system' ORDER BY seq"
    )
    return [r["a"] for r in rows if r["a"]]


async def state(hub, key: str):
    r = await hub.db.fetchone("SELECT value FROM slack_state WHERE key=?", (key,))
    return r["value"] if r else None


async def app_bridge(hub, tmp_path, **kw):
    return await setup(
        hub, tmp_path, default_room="room-general", peer_app_id=APP, peer_bot_id="B0CLV4JF9UG", **kw
    )


async def test_a_new_bot_user_and_bot_id_under_the_same_app_is_accepted_and_said_once(
    hub, tmp_path
):
    bridge, slack, _ = await app_bridge(hub, tmp_path)
    parent = await parent_of(hub, await ring(hub, bridge))
    slack.add(NEW_USER, "first from the reinstalled app", thread_ts=parent, **NEW)
    slack.add(NEW_USER, "and another, a different text", thread_ts=parent, **NEW)
    assert await bridge.poll_once() == 2
    assert [m["body"] for m in await spectre_messages(hub)] == [
        "first from the reinstalled app",
        "and another, a different text",
    ]
    assert (await state(hub, "peer_user"), await state(hub, "peer_bot")) == (
        NEW_USER,
        NEW_BOT,
    )  # recorded as the last known
    assert await ops_lines(hub) == [
        "slack_peer_changed"
    ]  # ONE line for the change, not one per message
    (a,) = await audits(hub, "bridge.slack.peer_changed")
    assert (a["user_from"], a["user_to"], a["bot_from"], a["bot_to"]) == (
        PEER,
        NEW_USER,
        "B0CLV4JF9UG",
        NEW_BOT,
    )
    notice = await hub.db.fetchone(
        "SELECT body FROM messages WHERE kind='system' AND room_id LIKE 'dm:ayman:%'"
    )
    assert (
        NEW_USER in notice["body"] and NEW_BOT in notice["body"]
    )  # Ayman gets the ids; #ops does not


async def test_the_original_identity_changes_nothing_and_says_nothing(hub, tmp_path):
    bridge, slack, _ = await app_bridge(hub, tmp_path)
    parent = await parent_of(hub, await ring(hub, bridge))
    slack.add(PEER, "from the known bot", thread_ts=parent, bot_id="B0CLV4JF9UG", app_id=APP)
    assert await bridge.poll_once() == 1
    assert await ops_lines(hub) == [] and await state(hub, "peer_user") is None


async def test_another_app_a_person_and_our_own_bot_are_never_the_peer(hub, tmp_path):
    bridge, slack, _ = await app_bridge(hub, tmp_path, owner_user=AYMAN)
    await bridge._identify()
    parent = await parent_of(hub, await ring(hub, bridge))
    slack.add(
        NEW_USER,
        "another app, with a bot id",
        thread_ts=parent,
        bot_id="B0OTHERBOT1",
        app_id="A0OTHERAPP1",
    )
    slack.add(
        NEW_USER, "same app id but no bot id (not stamped by Slack)", thread_ts=parent, app_id=APP
    )
    slack.add(AYMAN, "the owner typing, no app stamp", thread_ts=parent)
    slack.add(
        bridge.bot_user_id, "our own bot, even carrying the app's ids", thread_ts=parent, **NEW
    )
    assert await bridge.poll_once() == 0
    assert await spectre_messages(hub) == [] and await state(hub, "peer_user") is None
    slack.add(NEW_USER, "positive control: the app", thread_ts=parent, **NEW)
    assert await bridge.poll_once() == 1


async def test_the_app_under_the_owners_own_user_is_the_peer_but_never_the_owner(hub, tmp_path):
    bridge, slack, clock = await app_bridge(hub, tmp_path, owner_user=AYMAN)
    await bridge._identify()
    mid = await ring(hub, bridge)
    parent = await parent_of(hub, mid)
    slack.add(AYMAN, "Ayman typing himself", thread_ts=parent)  # no app_id, no bot_id
    slack.add(AYMAN, "bot id only", thread_ts=parent, bot_id=NEW_BOT)
    slack.add(
        AYMAN,
        "another app under his user",
        thread_ts=parent,
        bot_id="B0OTHERBOT1",
        app_id="A0OTHERAPP1",
    )
    slack.add(AYMAN, "app id only, no bot stamp", thread_ts=parent, app_id=APP)
    slack.add(bridge.bot_user_id, "our own bot with the app ids", thread_ts=parent, **NEW)
    assert await bridge.poll_once() == 0
    assert await spectre_messages(hub) == []
    slack.add(AYMAN, "Instinct under his account", thread_ts=parent, **NEW)
    assert await bridge.poll_once() == 1
    got = await spectre_messages(hub)
    assert [m["body"] for m in got] == ["Instinct under his account"]
    sender = await hub.db.fetchone(
        "SELECT sender_id FROM messages WHERE body=?", ("Instinct under his account",)
    )
    assert sender["sender_id"] == "spectre"  # the peer's agent (untrusted tier), never the owner's
    assert await state(hub, "peer_user") == AYMAN
    notes = await hub.db.fetchall(
        "SELECT body FROM messages WHERE body LIKE '%under your Slack account%'"
    )
    assert len(notes) == 1 and "never yours" in notes[0]["body"]


async def test_without_an_app_id_the_member_id_check_is_unchanged(hub, tmp_path):
    bridge, slack, _ = await setup(hub, tmp_path, default_room="room-general")
    parent = await parent_of(hub, await ring(hub, bridge))
    slack.add(NEW_USER, "a new user id, no app configured", thread_ts=parent, **NEW)
    assert await bridge.poll_once() == 0
    slack.add(PEER, "the configured member", thread_ts=parent)
    assert await bridge.poll_once() == 1


async def test_a_dropped_app_reply_in_a_bridged_thread_is_said_once_an_hour_never_with_content(
    hub, tmp_path
):
    bridge, slack, clock = await app_bridge(hub, tmp_path)
    parent = await parent_of(hub, await ring(hub, bridge))
    secret = "the private text of the dropped reply"
    slack.add("U0OTHER1111", secret, thread_ts=parent, bot_id="B0OTHERBOT1", app_id="A0OTHERAPP1")
    slack.add(
        "U0OTHER2222",
        "and a second one",
        thread_ts=parent,
        bot_id="B0OTHERBOT2",
        app_id="A0OTHERAPP2",
    )
    await bridge.poll_once()
    slack.add(
        "U0OTHER3333",
        "a third, later in the same hour",
        thread_ts=parent,
        bot_id="B0OTHERBOT3",
        app_id="A0OTHERAPP3",
    )
    clock.advance(600)
    await bridge.poll_once()
    assert await ops_lines(hub) == ["slack_reply_dropped"]  # one for the hour
    (a,) = await audits(hub, "bridge.slack.drop_alert")
    assert a["reason"] == "not_peer" and a["app_id"] == "A0OTHERAPP1"
    everything = json.dumps(
        [
            dict(r)
            for r in await hub.db.fetchall(
                "SELECT body, data FROM messages UNION ALL SELECT detail, '' FROM audit_log"
            )
        ]
    )
    assert secret not in everything
    clock.advance(3600)
    slack.add(
        "U0OTHER4444", "an hour later", thread_ts=parent, bot_id="B0OTHERBOT4", app_id="A0OTHERAPP4"
    )
    await bridge.poll_once()
    assert await ops_lines(hub) == ["slack_reply_dropped", "slack_reply_dropped"]
    # Ayman's own thread reply, and a human with no app, say nothing
    slack.add(AYMAN, "Ayman replies in the thread", thread_ts=parent)
    clock.advance(7200)
    await bridge.poll_once()
    assert len(await ops_lines(hub)) == 2


async def test_replay_posts_what_the_old_rule_dropped_into_its_thread_once(hub, tmp_path):
    # the old rule, as it was: the member id AND the bot id are pinned, so the reinstalled app's replies were dropped
    old, slack, clock = await setup(
        hub, tmp_path, default_room="room-general", peer_app_id="A0STALEAPP1"
    )
    mid = await ring(hub, old)
    parent = await parent_of(hub, mid)
    for text in ("reply one", "reply two", "reply three"):
        slack.add(NEW_USER, text, thread_ts=parent, **NEW)
    clock.advance(60)
    assert await old.poll_once() == 0
    rows = await hub.db.fetchall("SELECT outcome FROM slack_seen WHERE outcome='dropped:not_peer'")
    assert len(rows) == 3 and await spectre_messages(hub) == []
    # the fixed rule, a restart: replay once, then normal polling
    fixed = SlackBridge(hub.db, old.s.__class__("spectre", old.s.channel, PEER, old.s.token_file, peer_app_id=APP, default_room="room-general"),
                        get_limits(hub.app.state), hub.app.state, http=slack.client(), clock=clock)  # fmt: skip
    await fixed._replay()
    assert await fixed.poll_once() == 3
    got = await spectre_messages(hub)
    assert [m["body"] for m in got] == ["reply one", "reply two", "reply three"]
    assert {m["thread_root"] for m in got} == {mid}  # in their thread
    # the drop was said when it happened (one line), the replay raised no second one, the change is said once
    assert await ops_lines(hub) == ["slack_reply_dropped", "slack_peer_changed"]
    clock.advance(600)
    assert await fixed.poll_once() == 0
    await fixed._replay()  # a second start: nothing to do
    clock.advance(600)
    assert await fixed.poll_once() == 0
    assert len(await spectre_messages(hub)) == 3  # exactly once
    # a reply dropped for good (another app) is dropped again, not posted
    assert await state(hub, "replay_v")


async def test_replay_looks_back_a_week_not_three_days_and_leaves_other_drops_alone(hub, tmp_path):
    old, slack, clock = await setup(
        hub, tmp_path, default_room="room-general", peer_app_id="A0STALEAPP1"
    )
    parent = await parent_of(hub, await ring(hub, old))
    slack.add(NEW_USER, "a reply from the app", thread_ts=parent, **NEW)
    slack.add(
        "U0OTHER1111",
        "a reply from another app",
        thread_ts=parent,
        bot_id="B0OTHERBOT1",
        app_id="A0OTHERAPP1",
    )
    clock.advance(60)
    await old.poll_once()
    clock.advance(
        5 * 86400
    )  # five days on: past the three-day thread window, inside the replay window
    fixed = SlackBridge(hub.db, old.s.__class__("spectre", old.s.channel, PEER, old.s.token_file, peer_app_id=APP, default_room="room-general"),
                        get_limits(hub.app.state), hub.app.state, http=slack.client(), clock=clock)  # fmt: skip
    await fixed._replay()
    assert await fixed.poll_once() == 1
    assert [m["body"] for m in await spectre_messages(hub)] == ["a reply from the app"]


async def test_the_peers_identical_reply_twice_in_a_thread_is_one_reply(hub, tmp_path):
    bridge, slack, _ = await app_bridge(hub, tmp_path)
    parent = await parent_of(hub, await ring(hub, bridge))
    slack.add(PEER, "On it, will report back.", thread_ts=parent, **OLD)
    slack.add(
        PEER, "On it, will report back.", thread_ts=parent, **OLD
    )  # a second later: the same reply
    assert await bridge.poll_once() == 1
    assert len(await spectre_messages(hub)) == 1
    rows = await hub.db.fetchall("SELECT outcome FROM slack_seen WHERE outcome='dropped:duplicate'")
    assert len(rows) == 1
    slack.add(PEER, "A different reply.", thread_ts=parent, **OLD)
    slack.n += 300  # ...and the same words again five minutes later are a new reply
    slack.add(PEER, "On it, will report back.", thread_ts=parent, **OLD)
    assert await bridge.poll_once() == 2
    assert len(await spectre_messages(hub)) == 3


async def test_replay_reaches_ten_days_back_once_for_the_owner_app_rule(hub, tmp_path):
    old, slack, clock = await setup(
        hub, tmp_path, default_room="room-general", peer_app_id=APP, owner_user=AYMAN
    )
    await old._identify()
    parent = await parent_of(hub, await ring(hub, old))
    slack.add(AYMAN, "Instinct as Ayman, ten days ago", thread_ts=parent, **NEW)
    clock.advance(60)
    old._is_peer = lambda m: False  # the rule before this change, which dropped it
    assert await old.poll_once() == 0
    del old._is_peer
    clock.advance(10 * 86400)
    await old._state("replay_v")
    await old._set_state(
        "replay_v", "peer-by-app-1"
    )  # replay already ran once under the earlier rule
    await old._replay()
    assert await old.poll_once() == 1
    clock.advance(600)
    await old._replay()
    assert await old.poll_once() == 0
    assert [m["body"] for m in await spectre_messages(hub)] == ["Instinct as Ayman, ten days ago"]
