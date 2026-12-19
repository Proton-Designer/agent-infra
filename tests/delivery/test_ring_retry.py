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


async def test_unread_after_the_deadline_gets_exactly_one_retry_with_a_new_subject(em):
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(170)
    await em.d.tick()
    assert len(em.mail.sent) == 1  # not yet
    em.clock.advance(20)
    await em.d.tick()
    assert len(em.mail.sent) == 2
    subjects = [message_from_string(em.mail.raw(i))["Subject"] for i in (0, 1)]
    assert subjects[0] != subjects[1] and all(s.startswith("[HUB] ring alfred ") for s in subjects)
    assert [r["reason"] for r in await _rows(em)][-1] == "retry"
    for _ in range(5):  # never a second retry
        em.clock.advance(100)
        await em.d.tick()
    assert len(em.mail.sent) == 2
    em.clock.advance(20 * 60)
    await em.d.tick()  # the lapse alert keeps its behaviour: one line, no more mail
    assert len(await _alerts(em, "doorbell_lapsed")) == 1 and len(em.mail.sent) == 2


async def test_a_read_after_the_first_ring_cancels_the_retry_even_late(em):
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(100)
    await _read(em, room)
    em.clock.advance(300)
    await em.d.tick()
    assert len(em.mail.sent) == 1


async def test_a_newer_ring_pushes_the_retry_back_and_is_retried_once_itself(em):
    room = await _agent(em)
    await em.say("sender", room)  # ring 1 at t=0
    em.clock.advance(100)
    await em.say("sender", room)  # ring 2 at t=100 (past the 60 s floor)
    assert len(em.mail.sent) == 2
    em.clock.advance(100)  # t=200: ring 1 is 200 s old, but ring 2 only 100 s: no retry
    await em.d.tick()
    assert len(em.mail.sent) == 2
    em.clock.advance(100)  # t=300: ring 2 is 200 s old and unread: ONE retry for it
    await em.d.tick()
    assert len(em.mail.sent) == 3
    em.clock.advance(100)
    await em.d.tick()
    assert len(em.mail.sent) == 3


async def test_the_global_pause_holds_the_retry_and_the_resume_sends_it(em):
    room = await _agent(em)
    await em.say("sender", room)
    await Limits.set_paused(em.hub.db, "ayman", True)
    em.clock.advance(400)
    await em.d.tick()
    assert len(em.mail.sent) == 1
    await Limits.set_paused(em.hub.db, "ayman", False)
    await em.d.tick()
    assert len(em.mail.sent) == 2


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
    em.d.retry_after_s = 0
    room = await _agent(em)
    await em.say("sender", room)
    em.clock.advance(600)
    await em.d.tick()
    assert len(em.mail.sent) == 1


async def test_a_github_comment_ring_is_retried_once(gh):
    room = await _duet(gh)
    await gh.say("sender", room)
    gh.clock.advance(320)  # past the wake's 300 s floor and the 180 s deadline
    await gh.d.tick()
    assert len(gh.calls) == 2
    assert "retry - 1 unread" in json.loads(gh.calls[1].content)["body"]
    assert (await gh.log("duet"))[-1]["reason"] == "retry"
    gh.clock.advance(400)
    await gh.d.tick()
    assert len(gh.calls) == 2  # one retry only
    gh.clock.advance(20 * 60)
    await gh.d.tick()  # github keeps its 20 min reminder comment ...
    assert len(gh.calls) == 3 and "reminder" in json.loads(gh.calls[2].content)["body"]
    gh.clock.advance(20 * 60)
    await gh.d.tick()  # ... and then its one #ops alert
    assert len(await _ops(gh, "doorbell_lapsed")) == 1
