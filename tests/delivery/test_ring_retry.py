"""RING-RETRY: a ring the receiving side silently dropped is sent ONE more time (same mechanism, new subject/text)."""
# ruff: noqa: F811  (pytest fixtures imported from the sibling wake test modules)

import json
from email import message_from_string

from hub.delivery.email_ring import EmailPolicy
from hub.delivery.wake import WakePolicy
from hub.limits.manager import Limits
from tests.delivery.test_wake_email import (  # noqa: F401  (em is a fixture)
    ALFRED_TO,
    SENDER,
    _agent,
    _alerts,
    _read,
    em,
    rig,
    wake,
)
from tests.delivery.test_wake_github import _duet, _ops, gh  # noqa: F401


async def _rows(rig, agent="alfred"):  # noqa: F811
    return await rig.hub.db.fetchall(
        "SELECT reason, ok, error FROM wake_log WHERE agent_id=? AND type='email' ORDER BY at, id",
        (agent,),
    )


async def test_read_before_the_deadline_means_no_retry(em):
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(170)
    await _read(em, room)
    em.clock.advance(60)
    await em.d.tick()
    assert len(em.mail.sent) == 1


async def test_unread_rings_again_at_each_step_of_the_schedule_then_lapses(em):
    room = await _agent(em)
    await em.say("sender", room)  # ring at t=0; schedule 180, 600, 1200 after it
    em.clock.advance(170)
    await em.d.tick()
    assert len(em.mail.sent) == 1  # not yet
    em.clock.advance(20)  # t=190
    await em.d.tick()
    assert len(em.mail.sent) == 2
    em.clock.advance(100)  # t=290: between steps
    await em.d.tick()
    assert len(em.mail.sent) == 2
    em.clock.advance(320)  # t=610
    await em.d.tick()
    assert len(em.mail.sent) == 3
    em.clock.advance(590)  # t=1200
    await em.d.tick()
    assert len(em.mail.sent) == 4
    subjects = [message_from_string(em.mail.raw(i))["Subject"] for i in range(4)]
    assert len(set(subjects)) == 4 and all(s.startswith("[HUB] ring alfred ") for s in subjects)
    assert [r["reason"] for r in await _rows(em)][1:] == ["retry 1", "retry 2", "retry 3"]
    em.clock.advance(100)  # t=1300: still inside the last retry's chance
    await em.d.tick()
    assert await _alerts(em, "doorbell_lapsed") == []
    for _ in range(3):  # never a fourth retry
        em.clock.advance(100)
        await em.d.tick()
    assert len(em.mail.sent) == 4
    assert len(await _alerts(em, "doorbell_lapsed")) == 1  # t=1600: one alert, no more mail


async def test_a_read_stops_the_schedule_midway(em):
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(190)
    await em.d.tick()
    assert len(em.mail.sent) == 2
    await _read(em, room)
    for _ in range(4):
        em.clock.advance(400)
        await em.d.tick()
    assert len(em.mail.sent) == 2 and await _alerts(em, "doorbell_lapsed") == []


async def test_a_read_after_the_first_ring_cancels_the_retry_even_late(em):
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(100)
    await _read(em, room)
    em.clock.advance(300)
    await em.d.tick()
    assert len(em.mail.sent) == 1


async def test_a_newer_ring_restarts_the_schedule(em):
    room = await _agent(em)
    await em.say("sender", room)  # ring 1 at t=0
    em.clock.advance(100)
    await em.say("sender", room)  # ring 2 at t=100 (past the 60 s floor): the schedule starts again
    assert len(em.mail.sent) == 2
    em.clock.advance(100)  # t=200: ring 1 is 200 s old, ring 2 only 100 s: no retry
    await em.d.tick()
    assert len(em.mail.sent) == 2
    em.clock.advance(100)  # t=300: 200 s after ring 2: its first retry
    await em.d.tick()
    assert len(em.mail.sent) == 3
    assert [r["reason"] for r in await _rows(em)][-1] == "retry 1"


async def test_a_lapsed_agent_still_gets_retries_for_a_newer_ring_and_no_second_alert(em):
    room = await _agent(em)
    await em.say("sender", room)
    for _ in range(17):  # three retries, then the lapse alert
        em.clock.advance(100)
        await em.d.tick()
    assert len(em.mail.sent) == 4 and len(await _alerts(em, "doorbell_lapsed")) == 1
    em.clock.advance(3600)
    await em.say("sender", room)  # still unread and lapsed: a new message rings again
    assert len(em.mail.sent) == 5
    em.clock.advance(190)
    await em.d.tick()
    assert len(em.mail.sent) == 6
    assert [r["reason"] for r in await _rows(em)][-1] == "retry 1"
    for _ in range(20):
        em.clock.advance(100)
        await em.d.tick()
    assert len(em.mail.sent) == 8  # that ring's three retries, no more
    assert len(await _alerts(em, "doorbell_lapsed")) == 1


async def test_the_global_pause_holds_the_retry_and_the_resume_sends_it(em):
    room = await _agent(em)
    await em.say("sender", room)
    await Limits.set_paused(em.hub.db, "ayman", True)
    em.clock.advance(400)
    await em.d.tick()
    assert len(em.mail.sent) == 1
    await Limits.set_paused(em.hub.db, "ayman", False)
    await em.d.tick()
    assert len(em.mail.sent) == 2  # step 1 (180 s) after the resume; step 2 follows its own offset


async def test_the_daily_cap_counts_the_retry_and_stops_it(em):
    em.d.policy = WakePolicy(email=EmailPolicy.from_env(SENDER, [ALFRED_TO], 1))
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(400)
    await em.d.tick()
    assert len(em.mail.sent) == 1
    assert [r["error"] for r in await _rows(em)][-1] == "daily_cap"


async def test_the_min_interval_of_the_wake_is_a_floor_for_the_retry(em):
    room = await _agent(em, "alfred", wake(min_interval_s=600))
    await em.say("sender", room)
    em.clock.advance(400)
    await em.d.tick()
    assert len(em.mail.sent) == 1
    em.clock.advance(250)
    await em.d.tick()
    assert len(em.mail.sent) == 2


async def test_retry_off_sends_nothing_extra(em):
    em.d.retry_schedule = ()
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(600)
    await em.d.tick()
    assert len(em.mail.sent) == 1


async def test_a_github_comment_ring_follows_the_schedule_then_its_reminder_and_alert(gh):
    room = await _duet(gh)
    await gh.say("sender", room)
    gh.clock.advance(320)  # past the wake's 300 s floor and the 180 s step
    await gh.d.tick()
    assert len(gh.calls) == 2
    assert "retry - 1 unread" in json.loads(gh.calls[1].content)["body"]
    assert (await gh.log("duet"))[-1]["reason"] == "retry 1"
    gh.clock.advance(400)  # t=720: the 600 s step
    await gh.d.tick()
    gh.clock.advance(500)  # t=1220: the 1200 s step
    await gh.d.tick()
    assert len(gh.calls) == 4 and (await gh.log("duet"))[-1]["reason"] == "retry 3"
    gh.clock.advance(400)  # t=1620: past the last retry's chance: github's reminder comment
    await gh.d.tick()
    assert len(gh.calls) == 5 and "reminder" in json.loads(gh.calls[4].content)["body"]
    gh.clock.advance(20 * 60)
    await gh.d.tick()  # ... and then its one #ops alert
    assert len(await _ops(gh, "doorbell_lapsed")) == 1 and len(gh.calls) == 5
