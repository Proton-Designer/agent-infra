"""TASK-124: the github_comment wake (Duet's doorbell): content-free one-line PR comment, 5-minute coalescing, token order,
failures and lapse detection to #ops."""

import json

import httpx
import pytest

from hub.agents import service
from hub.delivery.wake import WakeDispatcher, WakePolicy, validate_wake
from tests.delivery.test_wake import SECRET, Rig, rig  # noqa: F401  (rig is a fixture)

TARGET = {"repo": "ayman/duet-doorbell", "pr": 7, "name": "Duet"}
WAKE = {"type": "github_comment", "target": TARGET, "min_interval_s": 300}


@pytest.fixture
def gh(rig):  # noqa: F811
    calls: list[httpx.Request] = []

    def handler(req):
        calls.append(req)
        return httpx.Response(handler.status, json={})

    handler.status = 201
    rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    rig.d._gh_token = lambda: "gh-cli-token"
    rig.d._secret = lambda item: "keychain-token"
    rig.calls, rig.handler = calls, handler
    return rig


async def _duet(rig):  # noqa: F811
    await rig.agent("duet", WAKE, tier="public")
    return await rig.dm("sender", "duet")


async def _ops(rig, alert=None):  # noqa: F811
    rows = await rig.hub.db.fetchall(
        "SELECT body, data FROM messages WHERE room_id='dm:ayman:system' AND kind='system' ORDER BY seq"
    )
    return [
        r["body"]
        for r in rows
        if alert is None or json.loads(r["data"] or "{}").get("alert") == alert
    ]


async def test_a_dm_posts_one_content_free_comment_with_the_gh_token(gh):
    room = await _duet(gh)
    await gh.say("sender", room)
    (req,) = gh.calls
    assert str(req.url) == "https://api.github.com/repos/ayman/duet-doorbell/issues/7/comments"
    assert req.headers["authorization"] == "Bearer gh-cli-token"
    text = json.loads(req.content)["body"]
    assert (
        text
        == "hub: 1 new message for Duet - from sender in a direct message. Read your hub inbox."
    )
    assert SECRET not in req.content.decode() and "gh-cli-token" not in json.dumps(await gh.log())
    assert (await gh.log("duet"))[-1]["type"] == "github_comment" and (await gh.log("duet"))[-1][
        "ok"
    ] == 1


async def test_keychain_is_the_fallback_when_gh_has_no_token(gh):
    gh.d._gh_token = lambda: None
    await gh.say("sender", await _duet(gh))
    assert gh.calls[0].headers["authorization"] == "Bearer keychain-token"


async def test_at_most_one_comment_per_five_minutes_later_wakes_fold_into_the_next(gh):
    room = await _duet(gh)
    await gh.say("sender", room)
    for _ in range(3):
        gh.clock.advance(60)
        await gh.say("sender", room)
    assert len(gh.calls) == 1
    gh.clock.advance(300)
    await gh.d.tick()
    assert len(gh.calls) == 2
    assert "3 new messages" in json.loads(gh.calls[1].content)["body"]
    gh.clock.advance(10)
    await gh.d.tick()
    assert len(gh.calls) == 2  # nothing pending


async def test_the_floor_is_five_minutes_even_if_configured_lower(gh):
    await gh.agent("duet", {**WAKE, "min_interval_s": 10}, tier="public")
    room = await gh.dm("sender", "duet")
    await gh.say("sender", room)
    gh.clock.advance(30)
    await gh.say("sender", room)
    assert len(gh.calls) == 1


@pytest.mark.parametrize("status,error", [(403, "http_403"), (404, "http_404"), (500, "http_500")])
async def test_failures_are_logged_and_posted_to_ops_once_an_hour(gh, status, error):
    gh.handler.status = status
    room = await _duet(gh)
    await gh.say("sender", room)
    assert (await gh.log("duet"))[-1]["error"] == error
    (post,) = await _ops(gh, "doorbell_failed")
    assert error in post and "ayman/duet-doorbell#7" in post and "gh-cli-token" not in post
    gh.clock.advance(301)
    await gh.say("sender", room)  # fails again within the hour: logged, not re-posted
    assert len(await _ops(gh, "doorbell_failed")) == 1


async def test_no_token_anywhere_is_logged_and_posted(gh):
    gh.d._gh_token = lambda: None
    gh.d._secret = lambda item: None
    await gh.say("sender", await _duet(gh))
    assert gh.calls == [] and (await gh.log("duet"))[-1]["error"] == "no_token"
    assert "agent-hub-github" in (await _ops(gh, "doorbell_failed"))[0]


async def _read(rig, room):  # noqa: F811
    top = (await rig.hub.db.fetchone("SELECT MAX(seq) s FROM messages"))["s"]
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE members SET last_read_seq=? WHERE room_id=? AND agent_id='duet'", (top, room)
        )


async def test_a_lapse_is_alerted_once_and_resets_when_duet_reads(gh):
    gh.d.retry_schedule = ()  # this test is the lapse path; RING-RETRY has its own tests (test_ring_retry.py)
    room = await _duet(gh)
    await gh.say("sender", room)
    gh.clock.advance(19 * 60)
    await gh.d.tick()
    assert await _ops(gh, "doorbell_lapsed") == [] and len(gh.calls) == 1
    gh.clock.advance(2 * 60)
    await gh.d.tick()  # 21 min: ONE reminder comment first, no #ops alert yet
    assert len(gh.calls) == 2 and "reminder - 1 unread" in json.loads(gh.calls[1].content)["body"]
    assert await _ops(gh, "doorbell_lapsed") == []
    gh.clock.advance(19 * 60)
    await gh.d.tick()
    assert await _ops(gh, "doorbell_lapsed") == [] and len(gh.calls) == 2  # no second reminder
    gh.clock.advance(2 * 60)
    await gh.d.tick()  # 20 min after the reminder, still unread: the alert, once
    (alert,) = await _ops(gh, "doorbell_lapsed")
    assert "Duet" in alert and "Open Duet once" in alert
    for _ in range(3):  # more rings and ticks while it is lapsed: no second alert
        gh.clock.advance(400)
        await gh.say("sender", room)
        await gh.d.tick()
    assert len(await _ops(gh, "doorbell_lapsed")) == 1
    await _read(gh, room)  # Duet reads: reset
    await gh.d.tick()
    gh.clock.advance(6 * 3600)  # sooner it is not said again
    await gh.say("sender", room)
    gh.clock.advance(21 * 60)
    await gh.d.tick()  # reminder again (the read reset the state)
    gh.clock.advance(21 * 60)
    await gh.d.tick()
    assert len(await _ops(gh, "doorbell_lapsed")) == 2


def _restarted(gh):  # noqa: F811
    """A new dispatcher on the same database and clock: what a hub restart gives."""
    d = WakeDispatcher(
        gh.hub.db, gh.hub.app.state.notifier, http=gh.d._http, clock=gh.clock, default_tz="UTC",
        policy=gh.d.policy, resolver=gh.d._resolve,
    )  # fmt: skip
    d._gh_token = gh.d._gh_token
    d._secret = gh.d._secret
    d.retry_schedule = ()  # these tests are the reminder/lapse path; RING-RETRY has its own (test_ring_retry.py)
    return d


async def test_a_pending_ring_and_a_lapse_survive_a_hub_restart(gh):
    room = await _duet(gh)
    await gh.say("sender", room)  # ring
    gh.clock.advance(10 * 60)
    gh.d = _restarted(gh)  # restart with the ring pending
    gh.clock.advance(11 * 60)
    await gh.d.tick()  # the 21 min since the ring were not forgotten: the reminder goes out
    assert len(gh.calls) == 2 and await _ops(gh, "doorbell_lapsed") == []
    gh.d = _restarted(gh)  # restart after the reminder: it is not sent twice
    gh.clock.advance(21 * 60)
    await gh.d.tick()
    assert len(gh.calls) == 2 and len(await _ops(gh, "doorbell_lapsed")) == 1
    gh.d = _restarted(gh)  # restart again while lapsed
    gh.clock.advance(400)
    await gh.say("sender", room)
    await gh.d.tick()
    assert len(await _ops(gh, "doorbell_lapsed")) == 1  # still one alert per lapse
    await _read(gh, room)
    await gh.d.tick()
    row = await gh.hub.db.fetchone("SELECT value FROM hub_state WHERE key='wake_rings'")
    assert '"duet"' not in row["value"]  # a read cleared both, persisted


async def test_no_alert_when_duet_reads_in_time(gh):
    room = await _duet(gh)
    await gh.say("sender", room)
    gh.clock.advance(5 * 60)
    await _read(gh, room)
    gh.clock.advance(30 * 60)
    await gh.d.tick()
    assert await _ops(gh, "doorbell_lapsed") == []


def test_target_validation():
    ok = validate_wake(WAKE)
    assert ok["target"] == TARGET
    for bad in (
        {"repo": "nope", "pr": 1}, {"repo": "a/b", "pr": 0}, {"repo": "a/b", "pr": "1"}, {"repo": "a/b", "pr": True},
        {"repo": "a/b"}, {"repo": "a/b", "pr": 1, "url": "https://x"}, {"repo": "a/b/c", "pr": 1},
        {"repo": "a/b", "pr": 1, "name": "bad<name>"},
    ):  # fmt: skip
        with pytest.raises(ValueError):
            validate_wake({"type": "github_comment", "target": bad})


async def test_only_an_admin_may_set_it_and_a_public_tier_agent_may_have_it(gh):
    await gh.hub.make("someone")
    await service.set_wake_for(gh.hub.db, "ayman", "sender", None)
    await gh.agent("duet", {"type": "none"}, tier="public")
    got = await service.set_wake_for(gh.hub.db, "ayman", "duet", WAKE, policy=WakePolicy())
    assert got is not None and got["type"] == "github_comment"
    with pytest.raises(service.AgentError):  # an agent cannot set it on itself
        await service.set_wake(gh.hub.db, "duet", WAKE, tier="public", admin=False)
    with pytest.raises(service.AgentError):
        await service.set_wake(gh.hub.db, "sender", WAKE, tier="local", admin=False)
