# ruff: noqa: F811
"""TASK-237: quota-aware delivery. Percentages from the agent's own status line (or its team host); near the limit new requests
wait for the reset, Ayman's words and anything urgent never do, and old or missing readings change nothing."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from hub.auth import scopes as sc
from hub.auth.deps import AuthContext
from hub.console import agents as console_agents
from hub.delivery import briefing, quota
from hub.limits import get_limits
from hub.messages import service as messages
from hub.messages import system_posts
from tests.delivery.conftest import hub  # noqa: F401


@pytest.fixture
def on(hub):
    hub.app.state.settings.quota_aware = True
    quota.configure(80, 90)
    return hub


async def usage(hub, token, pct, *, resets_in=3600, age=0, **extra):
    now = time.time()
    body = {
        "five_hour_pct": pct,
        "five_hour_resets_at": now + resets_in,
        "captured_at": now - age,
        **extra,
    }
    return await hub.client.post("/v1/agents/me/usage", headers=hub.h(token), json=body)


async def dm(hub, token, to, content, **kw):
    r = await hub.client.post(
        f"/v1/dm/{to}/messages", headers=hub.h(token), json={"body": content, **kw}
    )
    assert r.status_code in (200, 201), r.text
    return r.json()


async def inbox(hub, token) -> list[dict]:
    r = await hub.client.get("/v1/inbox?limit=100", headers=hub.h(token))
    return r.json()["messages"]


async def texts(hub, token) -> list[str]:
    return [m["content"] for m in await inbox(hub, token)]


async def pair(hub):
    return await hub.make("boss"), await hub.make("w1")


async def test_off_by_default_no_reading_is_kept_and_nothing_is_held(hub):
    boss, w1 = await pair(hub)
    assert (await usage(hub, w1, 99)).json() == {"enabled": False}
    assert await hub.db.fetchone("SELECT 1 FROM agent_usage") is None
    await dm(hub, boss, "w1", "please do it", requires_ack=True)
    assert await texts(hub, w1) == ["please do it"]


async def test_a_reading_is_numbers_only_and_speaks_for_its_token(on):
    boss, w1 = await pair(on)
    assert (await on.client.post("/v1/agents/me/usage", json={})).status_code == 401
    extras: list[dict[str, Any]] = [{"agent_id": "boss"}, {"note": "secret"}]
    for extra in extras:
        assert (await usage(on, w1, 10, **extra)).status_code == 422
    assert (await usage(on, w1, 10)).json() == {"enabled": True}
    rows = await on.db.fetchall("SELECT agent_id FROM agent_usage")
    assert [r["agent_id"] for r in rows] == ["w1"]


@pytest.mark.parametrize(
    ("pct", "resets_in", "age", "held"),
    [
        (89, 3600, 0, False),
        (90, 3600, 0, True),
        (99, 3600, quota.FRESH_S + 60, False),  # stale reading = unknown
        (99, -60, 0, False),  # that window has already reset
    ],
)
async def test_only_a_fresh_reading_over_the_line_holds_a_request(on, pct, resets_in, age, held):
    boss, w1 = await pair(on)
    await usage(on, w1, pct, resets_in=resets_in, age=age)
    sent = await dm(on, boss, "w1", "please do it", requires_ack=True)
    assert (await texts(on, w1) == []) is held
    if held:
        assert sent["delivery"]["state"] == "held_quota"
        assert sent["delivery"]["note"].startswith("held until ~")
        assert await quota.held(on.db, sent["seq"])
    else:
        assert await quota.held(on.db, sent["seq"]) == {}


async def test_owner_stop_notices_and_plain_chat_are_never_held(on):
    boss, w1 = await pair(on)
    await usage(on, w1, 99)
    await dm(on, boss, "w1", "just so you know")
    hubs_own = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")
    stop = {"kind": "directive", "event": "stop", "to": "w1", "role": "holder"}
    await messages.send_dm(
        on.db, hubs_own, "w1", "stop that", data=stop, limits=get_limits(on.app.state)
    )
    owner = AuthContext("ayman", "human", "owner", "permanent", None, sc.ALL_SCOPES, "test")
    await messages.send_dm(
        on.db, owner, "w1", "from Ayman", requires_ack=True, limits=get_limits(on.app.state)
    )
    assert await texts(on, w1) == ["just so you know", "stop that", "from Ayman"]
    assert await on.db.fetchone("SELECT 1 FROM quota_holds") is None


async def test_a_directive_the_hub_sends_is_held_and_a_peer_cannot_write_one(on):
    boss, w1 = await pair(on)
    await usage(on, w1, 99)
    new = {"kind": "directive", "event": "new", "to": "w1", "role": "holder"}
    r = await on.client.post(
        "/v1/dm/w1/messages", headers=on.h(boss), json={"body": "x", "data": new}
    )
    assert r.status_code == 422
    hubs_own = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")
    sent = await messages.send_dm(
        on.db, hubs_own, "w1", "new work", data=new, limits=get_limits(on.app.state)
    )
    assert list(await quota.held(on.db, sent["seq"])) == ["w1"]


async def test_held_work_is_released_at_the_reset_even_if_the_agent_read_past_it(on):
    boss, w1 = await pair(on)
    await usage(on, w1, 95, resets_in=3600)
    held = await dm(on, boss, "w1", "big job", requires_ack=True)
    later = await dm(on, boss, "w1", "fyi only")
    assert await texts(on, w1) == ["fyi only"]
    peek = (await on.client.get("/v1/inbox/peek", headers=on.h(w1))).json()
    assert peek["unread"] == 1
    await on.client.post("/v1/inbox/read", headers=on.h(w1), json={"up_to_seq": later["seq"]})

    async def status():
        r = await on.client.get(f"/v1/messages/{held['id']}/status", headers=on.h(boss))
        return r.json()["state"]

    assert await status() == "held_quota"  # a cursor past it did not read it
    assert await quota.release(on.db, on.app.state.notifier) == 0  # the window has not reset
    soon = datetime.now(UTC) + timedelta(seconds=3700)
    assert await quota.release(on.db, on.app.state.notifier, soon) == 1
    got = await inbox(on, w1)
    assert len(got) == 1 and got[0]["from"]["id"] == "system" and held["id"] in got[0]["content"]
    assert "big job" not in got[0]["content"]  # ids only: the words come with their own envelope
    assert await status() != "read"  # not until the notice is
    me = AuthContext("w1", "sdk_worker", "local", "permanent", None, sc.ALL_SCOPES, "test")
    assert (await messages.get_one(on.db, me, held["id"]))["content"] == "big job"
    assert await quota.release(on.db, on.app.state.notifier, soon) == 0  # once only


async def test_a_fresh_reading_under_the_line_releases_early_and_so_does_switching_off(on):
    boss, w1 = await pair(on)
    await usage(on, w1, 95)
    await dm(on, boss, "w1", "job one", requires_ack=True)
    await usage(on, w1, 3)
    assert await quota.release(on.db, on.app.state.notifier) == 1
    assert "job one" in await texts(on, w1)  # still ahead of the cursor: it simply shows again
    await usage(on, w1, 95)
    await dm(on, boss, "w1", "job two", requires_ack=True)
    await quota.switch_off(on.db, on.app.state.notifier)
    assert "job two" in await texts(on, w1)
    assert await on.db.fetchone("SELECT 1 FROM agent_usage") is None


async def test_near_the_limit_room_chatter_is_a_header_and_what_is_addressed_stays_whole(on):
    boss, w1 = await pair(on)
    long = "x" * 600
    await on.client.post("/v1/rooms/room-general/messages", headers=on.h(boss), json={"body": long})
    await dm(on, boss, "w1", long)

    def lite(msgs):
        return {
            m["room"]["id"] if isinstance(m["room"], dict) else m["room"]: bool(m.get("lite"))
            for m in msgs
        }

    await usage(on, w1, 79)
    assert not any(m.get("lite") for m in await inbox(on, w1))
    await usage(on, w1, 80)
    got = await inbox(on, w1)
    assert sorted(bool(m.get("lite")) for m in got) == [False, True]
    assert [m["content"] for m in got if not m.get("lite")] == [long]


async def test_a_team_hosts_reading_counts_and_nonsense_is_ignored(on):
    await on.make("w1")
    await quota.record_host(on.db, "w1", {"five_hour_pct": "high"})
    assert await quota.current(on.db) == {}
    await quota.record_host(
        on.db,
        "w1",
        {"five_hour_pct": 91, "five_hour_resets_at": time.time() + 60, "captured_at": time.time()},
    )
    assert await quota.current(on.db) == {"w1": 91}


async def test_a_reset_time_far_away_never_holds_longer_than_one_window(on):
    boss, w1 = await pair(on)
    await usage(on, w1, 99, resets_in=30 * 86400)
    sent = await dm(on, boss, "w1", "job", requires_ack=True)
    until = (await quota.held(on.db, sent["seq"]))["w1"]
    left = datetime.fromisoformat(until.replace("Z", "+00:00")) - datetime.now(UTC)
    assert left <= timedelta(seconds=quota.WINDOW_S + 5)


async def test_the_agents_card_shows_the_five_hour_figure_and_what_it_is_holding(on):
    boss, w1 = await pair(on)
    await usage(on, w1, 93)
    await dm(on, boss, "w1", "job", requires_ack=True)
    got = await console_agents.agent_cards(on.db)
    card = next(
        c for d in got["devices"] for k in ("agents", "sessions") for c in d[k] if c["id"] == "w1"
    )
    assert card["five_hour"] == 93
    assert "holding 1" in [f["label"] for f in card["flags"]]


async def test_only_the_hub_or_ayman_can_say_urgent(on):
    """eng2 review: data is the sender's, so a peer's `urgent` buys nothing."""
    boss, w1 = await pair(on)
    await usage(on, w1, 99)
    sent = await dm(on, boss, "w1", "now!", requires_ack=True, data={"urgent": True})
    assert list(await quota.held(on.db, sent["seq"])) == ["w1"]
    hubs_own = AuthContext("system", "system", "owner", "permanent", None, sc.ALL_SCOPES, "system")
    sent = await messages.send_dm(
        on.db,
        hubs_own,
        "w1",
        "alarm",
        data={"urgent": True},
        requires_ack=True,
        limits=get_limits(on.app.state),
    )
    assert await quota.held(on.db, sent["seq"]) == {}


async def test_the_briefing_shows_held_items_as_held_not_as_waiting_for_an_answer(on):
    boss, w1 = await pair(on)
    await usage(on, w1, 99)
    held = await dm(on, boss, "w1", "job", requires_ack=True)
    got = await briefing.build(on.db, "w1")
    assert got["summary"] == "1 for you, 0 need an answer, 1 held until your usage window resets"
    [line] = got["items"]
    assert "held until ~" in line and held["id"] in line and "ack wanted" not in line
    await quota.release(on.db, on.app.state.notifier, datetime.now(UTC) + timedelta(hours=2))
    got = await briefing.build(on.db, "w1")
    assert "held" not in got["summary"] and "1 needs an answer" in got["summary"]


async def test_a_read_during_a_release_sees_the_notice_only_with_what_it_releases(on, monkeypatch):
    boss, w1 = await pair(on)
    await usage(on, w1, 95)
    await dm(on, boss, "w1", "held job", requires_ack=True)
    await usage(on, w1, 3)
    real = system_posts.insert_agent

    async def slow(*args, **kw):
        out = await real(*args, **kw)
        await asyncio.sleep(0.2)  # the notice is in; the hold is not yet marked released
        return out

    monkeypatch.setattr(system_posts, "insert_agent", slow)
    job = asyncio.create_task(quota.release(on.db, None))
    await asyncio.sleep(0.05)
    got = await texts(on, w1)
    await job
    assert ("held job" in got) == any("released now" in t for t in got), got


async def test_nobody_reads_a_message_before_its_hold_is_stored(on, monkeypatch):
    boss, w1 = await pair(on)
    await usage(on, w1, 95)
    real = quota.hold_new

    async def slow(c, **kw):
        await asyncio.sleep(0.2)  # the message row is in; its hold is not yet
        return await real(c, **kw)

    monkeypatch.setattr(quota, "hold_new", slow)
    job = asyncio.create_task(dm(on, boss, "w1", "must be held", requires_ack=True))
    await asyncio.sleep(0.05)
    assert "must be held" not in await texts(on, w1)
    await job
    assert "must be held" not in await texts(on, w1)


async def test_a_thread_reply_asking_for_work_is_held_from_an_over_quota_member_of_the_thread(on):
    """THREAD-RING: a reply in a thread I started is for me, so the over-quota hold applies to it like a DM or a mention."""
    boss, w1 = await pair(on)
    bystander = await on.make("bystander")
    root = (
        await on.client.post(
            "/v1/rooms/room-general/messages", headers=on.h(w1), json={"body": "my thread"}
        )
    ).json()["id"]
    for token in (w1, bystander):
        assert (await usage(on, token, 99)).status_code == 200
    r = await on.client.post(
        "/v1/rooms/room-general/messages",
        headers=on.h(boss),
        json={"body": "please do this in your thread", "thread_root": root, "requires_ack": True},
    )
    assert r.status_code in (200, 201), r.text
    seq = r.json()["seq"]
    held = {
        x["agent_id"]
        for x in await on.db.fetchall("SELECT agent_id FROM quota_holds WHERE seq=?", (seq,))
    }
    assert held == {
        "w1"
    }  # the thread's author; the over-quota bystander is not addressed and is not held
