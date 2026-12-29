"""Investigator B, item 6. Tests state what SHOULD hold; a failure on main is a reproduction."""

import json

import httpx
import pytest

from hub.delivery import unread
from hub.messages import attention
from tests.delivery.test_unread_alarm import CFG, told
from tests.delivery.test_wake import NTFY, ROUTINE_URL, rig  # noqa: F401
from tests.delivery.test_wake_github import _duet, gh  # noqa: F401


@pytest.fixture
def owner_on(gh):  # noqa: F811
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    yield gh
    attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def classes(rig):  # noqa: F811
    return [
        (r["cls"], json.loads(r["data"])["alert"])
        for r in await rig.hub.db.fetchall(
            "SELECT a.cls, m.data FROM attention_items a JOIN messages m ON m.seq=a.seq WHERE m.room_id='dm:ayman:system' ORDER BY m.seq"
        )
    ]


async def stamp(rig, seq):  # noqa: F811
    async with rig.hub.db.write() as c:
        await c.execute(
            "UPDATE messages SET created_at=? WHERE seq=?",
            (rig.clock().strftime("%Y-%m-%dT%H:%M:%S.000Z"), seq),
        )


async def run(rig, minutes, alarm=False):  # noqa: F811
    for _ in range(int(minutes)):
        rig.clock.advance(60)
        await rig.d.tick()
        if alarm:
            await unread.sweep(rig.hub.db, rig.hub.app.state.notifier, CFG, rig.clock())


async def test_a_23_dec_replayed_three_days_dead_receiver(owner_on):
    """What the hub did 23-26 Dec (alarm not yet built): GitHub answers 201 to every comment, nobody reads."""
    r = owner_on
    room = await _duet(r)
    for _ in range(72):
        await r.say("sender", room)
        await run(r, 60)
    log = [x for x in await r.log("duet") if x["type"] == "github_comment"]
    cls = await classes(r)
    print(f"rings {len(log)}, ok {sum(x['ok'] for x in log)}; what Ayman got in 3 days: {cls}")
    assert any(c == attention.INTERRUPT for c, _ in cls), "254-style success, one silent REPORT line"


async def test_b_the_silent_lapse_line_must_not_mute_the_new_alarm(owner_on):
    """The shipped unread alarm: a room post rings first (notify=all) and lapses silently; then a DM, even Ayman's, waits."""
    r = owner_on
    room = await _duet(r)
    await r.set_notify("room-general", "duet", "all")
    await stamp(r, await r.say("sender", "room-general"))
    await run(r, 60, alarm=True)
    assert [a for _, a in await classes(r)] == ["doorbell_lapsed"]
    seq = await r.say("sender", room)
    await stamp(r, seq)
    owner_room = await r.dm("ayman", "duet")
    await stamp(r, await r.say("ayman", owner_room))
    await run(r, 24 * 60, alarm=True)
    cls = await classes(r)
    print("24 h after two unread DMs, one from Ayman:", cls, "| outage row:", await unread.outages(r.hub.db))
    assert any(c == attention.INTERRUPT for c, _ in cls)


async def test_b0_control_without_the_room_post_the_alarm_interrupts(owner_on):
    r = owner_on
    room = await _duet(r)
    await stamp(r, await r.say("sender", room))
    await run(r, 24 * 60, alarm=True)
    cls = await classes(r)
    print("control:", cls)
    assert (attention.INTERRUPT, "unread_alarm") in cls


async def test_c_any_call_by_another_chat_counts_as_reading(owner_on):
    """A second chat that names the same persona, or a run that only sends, heartbeats: the ring counts as read."""
    r = owner_on
    room = await _duet(r)
    await r.say("sender", room)
    for _ in range(6):
        await run(r, 9)
        async with r.hub.db.write() as c:
            await c.execute(
                "UPDATE presence SET heartbeat_at=? WHERE agent_id='duet'",
                (r.clock().strftime("%Y-%m-%dT%H:%M:%S.000Z"),),
            )
    log = await r.log("duet")
    print("rings:", [(x["reason"], x["ok"]) for x in log], "still tracked:", list(r.d._rings), "cls", await classes(r))
    assert "duet" in r.d._rings or await classes(r), "unread DM, but the ring was closed as read"


@pytest.mark.parametrize("kind", ["routine", "ntfy", "webhook", "github_comment", "email", "slack", "sms"])
@pytest.mark.parametrize("answer", [200, 401])
async def test_d_each_kind_dead_receiver_or_refused(rig, kind, answer):  # noqa: F811
    """200 = the transport took it and nobody read. 401 = the vendor refused it. Is it followed up? Is the owner told?"""
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    try:
        calls = []

        def handler(req):
            calls.append(req)
            return httpx.Response(answer, json={"claude_code_session_id": "s1"})

        from hub.delivery import email_ring
        from hub.delivery.wake import WakePolicy

        rig.d._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        rig.d._gh_token = lambda: "t"
        rig.d._secret = lambda item: "s"
        rig.d.policy = WakePolicy(
            http_hosts=frozenset({"ntfy.example.com", "api.example.com"}), secret_items=frozenset({"routine-tok"}),
            email=email_ring.EmailPolicy(sender="hub@example.com", recipients=frozenset({"alfred@example.com"})),
        )  # fmt: skip

        def mailer(*a):
            calls.append(a)
            if answer != 200:
                raise OSError("x")

        rig.d._mailer = mailer
        wake = {
            "routine": {"type": "routine", "target": {"url": ROUTINE_URL, "token_item": "routine-tok"}},
            "ntfy": NTFY,
            "webhook": {"type": "webhook", "target": {"url": "https://api.example.com/x", "token_item": "routine-tok"}},
            "github_comment": {"type": "github_comment", "target": {"repo": "a/b", "pr": 1}},
            "email": {"type": "email", "target": {"name": "alfred", "to": "alfred@example.com"}},
            "slack": {"type": "slack", "target": {}},
            "sms": {"type": "sms", "target": {}},
        }[kind]
        await rig.agent("bob", None)
        await rig.set_wake("bob", {**wake, "min_interval_s": 60})
        room = await rig.dm("sender", "bob")
        await rig.say("sender", room)
        await run(rig, 90)
        rows = [(x["ok"], x["error"]) for x in await rig.log("bob")]
        cls = await classes(rig)
        print(f"MATRIX {kind:15} answer {answer}: sends {len(calls)} log {rows[:2]} retries {len(calls) - 1} owner {cls}")
        assert cls, f"{kind}: nobody was told"
    finally:
        attention.configure(False, 8, "23:00-07:00", "America/Chicago")
