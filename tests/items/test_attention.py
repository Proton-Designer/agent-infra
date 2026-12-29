# ruff: noqa: F811
"""One way to his phone: every notice is a line in his system DM, hub/messages/attention.py decides whether it pushes, and the push
goes through the hub's one channel."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest

from hub.delivery.wake import NtfyPush, WakeDispatcher
from hub.items import plan, store
from hub.items.sender import NO_ATTENTION, NO_CHANNEL, QUIET_ID, QUIET_TEXT, Config, Sender
from hub.messages import attention, system_posts
from tests.delivery.conftest import hub  # noqa: F401
from tests.delivery.test_wake import POLICY, public_dns
from tests.items.conftest import Crash, Ev, FakePush, World, local
from tests.items.test_sender import mail_item, put, said, set_mode

MIN, DAY = timedelta(minutes=1), timedelta(days=1)
TOPIC = "https://ntfy.example.com/hub-ayman"
WAKE = {"type": "ntfy", "min_interval_s": 10, "target": {"url": TOPIC}}


async def set_wake(db, wake) -> None:
    async with db.write() as c:
        await c.execute(
            "UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake) if wake else None,)
        )


# ---- the wake dispatcher does not ring a second time
@pytest.mark.parametrize("critical", [True, False])
async def test_the_real_wake_dispatcher_does_not_ring_for_the_same_line(hub, monkeypatch, critical):
    monkeypatch.setattr(attention, "ON", True)  # the hub's start set it to the setting's default
    posts: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        posts.append(req)
        return httpx.Response(200)

    now = [local(10)]
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    notifier = hub.app.state.notifier
    await set_wake(hub.db, WAKE)
    push = NtfyPush(hub.db, POLICY, http=http, resolver=public_dns)
    sender = Sender(hub.db, push, Config(mode="on"), notifier=notifier)
    d: WakeDispatcher = hub.app.state.wake  # the hub's own, running
    d.policy, d._http, d._resolve, d._clock = POLICY, http, public_dns, lambda: now[0]
    tap = notifier.tap(maxsize=50)
    async with hub.db.write() as c:
        seen = store.Seen(kind="recording", aliases=(("gmail", "g1"),), seen_at=now[0])
        got = await store.upsert(c, seen, now[0])
        await sender.put(c, got.item_id or "", said("x", now[0], critical=critical), now[0])
    await sender.tick(now[0])
    await asyncio.sleep(1.5)  # it was told of the line, and has ticked
    line = tap.queue.get_nowait()[1]["seq"]
    now[0] += 5 * MIN
    await d.on_message(line)  # and once more, as after an overflow
    await d.tick()
    assert [(r.url.path.split("/")[1], r.content.decode()) for r in posts] == [
        ("hub-ayman", "News on the hub: call recording")
    ]
    # the same dispatcher does ring for a line of the hub's that nobody has judged
    await system_posts.notify_owner(
        hub.db, notifier, "y", {"alert": "x"}, cls=attention.INTERRUPT, subject="other"
    )
    await asyncio.sleep(1.5)
    assert [r.content.decode() for r in posts[1:]] == ["1 new direct message"]
    notifier.untap(tap)


# ---- his budget
async def test_the_ninth_ordinary_push_of_a_day_is_held_for_the_digest_and_critical_is_not(world):
    for n in range(10):
        await put(world, await mail_item(world, f"g{n}"), said(f"thing {n}", world.now))
    await world.run(local(10, 30))
    assert len(world.told()) == 8
    rows = await world.rows("SELECT text FROM item_outbox WHERE state='held' ORDER BY text")
    held = [r["text"] for r in rows]
    assert len(held) == 2 and all(x.startswith("held back: thing") for x in held)
    assert (await world.sender.status(world.now))["queue"] == {"held": 2}
    assert await attention.held_today(world.db, world.now) == 2
    await put(world, await mail_item(world, "g10"), said("urgent", world.now, critical=True))
    await world.run(local(19))
    assert [x for _, x in world.told()[8:9]] == ["urgent"]
    ((at, text),) = world.told()[9:]
    assert at == local(18) and text == await world.digest(*sorted(held))
    lines = await world.lines()
    assert len(lines) == 12 and sum(at is None for at, _ in lines) == 2  # each is in his DM once
    await put(world, await mail_item(world, "g11"), said("tomorrow", world.now))
    await world.run(local(9, day=11))
    assert [x for _, x in world.told()[10:]] == [await world.digest("held back: tomorrow")]


async def test_a_held_line_is_dropped_when_its_thing_changes_and_by_stop(world):
    world.events.append(Ev("e", local(21)))
    await world.run(local(10, 5))
    attention.BUDGET = 0  # put back by the fixture
    world.events[0].start = local(20)
    await world.run(local(10, 10))
    world.events[0].start = local(19)
    await world.run(local(10, 15))
    states = [
        r["state"] for r in await world.rows("SELECT state FROM item_outbox ORDER BY revision")
    ]
    assert states == ["canceled", "held"]
    await world.sender.stop(world.now)
    await world.sender.resume(world.now)
    await world.run(local(20))
    assert world.told() == []


# ---- a crash
@pytest.mark.parametrize("step", ["judge", "send", "_accepted"])
@pytest.mark.parametrize("critical", [True, False])
async def test_a_crash_between_the_line_and_the_push_one_line_one_push(
    world, monkeypatch, step, critical
):
    await world.run(local(10, 2))
    await put(world, await mail_item(world), said("news", world.now, critical=critical))
    owner = {"judge": attention, "send": world.push, "_accepted": world.sender}[step]
    real, died = getattr(owner, step), []

    async def dies(*args, **kw):
        if step == "send" and args[0] == QUIET_ID:
            return await real(*args, **kw)
        if not died:
            died.append(1)
            raise Crash
        return await real(*args, **kw)

    monkeypatch.setattr(owner, step, dies)
    await world.step()
    assert died and [x for _, x in await world.lines()] == ["news"]
    world.now += 5 * MIN  # a new process
    await world.run(local(10, 20))
    assert [x for _, x in world.told()] == ["news"]
    assert [x for _, x in await world.lines()] == ["news"]
    await world.one_line_per_push()


# ---- handed over ahead of time
async def test_a_reminder_gets_its_line_when_it_is_due(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(13, 59))
    assert len(world.push.held) == 3 and await world.lines() == []
    await world.run(local(14, 1))
    assert await world.lines() == [(local(14), "3:00 PM Blue Kite call")]
    await world.run(local(16))
    assert [at for at, _ in await world.lines()] == [local(14), local(14, 45)]
    assert await attention.pushes_today(world.db, world.now) == 0  # the hub's own reserve


async def test_reminders_that_rang_during_an_outage_get_their_lines_once(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(13, 50))
    world.mini = False
    await world.run(local(17))
    world.mini = True
    await world.run(local(18))
    lines = await world.lines()
    assert [at for at, _ in lines] == [local(14), local(14, 45), world.quiet()[0]]
    assert len(world.push.phone) == 3 and lines[2][1] == QUIET_TEXT
    await world.one_line_per_push()


async def test_a_cancelled_reminder_leaves_no_line(world):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(13))
    world.events.clear()
    await world.run(local(16))
    assert [x.split(":")[0] for _, x in await world.lines()] == ["Cancelled"]


async def test_an_ordinary_reminder_is_decided_when_it_is_due(world):
    world.events.append(Ev("e", local(15), alert=False))
    await world.run(local(14))
    assert set(world.push.held) == {QUIET_ID}
    attention.BUDGET = 0
    await world.run(local(16))
    assert world.told() == [] and [at for at, _ in await world.lines()] == [None]


async def test_every_quiet_push_is_one_line(world):
    for hour in (11, 13):
        await world.run(local(hour))
        world.mini = False
        await world.run(local(hour + 1))
        world.mini = True
    await world.run(local(16))
    assert len(world.quiet()) == 2
    assert await world.lines() == [(at, QUIET_TEXT) for at in world.quiet()]


async def test_the_quiet_push_costs_72_messages_a_day(world):
    sent = 0
    real = world.push.send

    async def count(push_id, *args):
        nonlocal sent
        sent += push_id == QUIET_ID
        await real(push_id, *args)

    world.push.send = count
    while world.now < local(10, day=11):
        await world.step()
        world.now += timedelta(seconds=30)
    assert sent == 72 and world.quiet() == []


# ---- switched on, and still silent
async def test_on_is_shadow_while_the_attention_dispatcher_is_off(world, monkeypatch):
    world.events.append(Ev("e", local(15), critical=True))
    await world.run(local(11))
    assert len(world.push.held) == 3
    monkeypatch.setattr(attention, "ON", False)
    assert await world.sender.mode() == "shadow"
    await world.run(local(16))
    assert (world.push.held, world.push.phone, await world.lines()) == ({}, [], [])
    status = await world.sender.status(world.now)
    assert (status["mode"], status["set_to"], status["why"]) == ("shadow", "on", [NO_ATTENTION])
    await set_mode(world, "off")
    assert (await world.sender.status(world.now))["why"] == []


async def test_without_an_ntfy_wake_everything_waits_and_the_status_says_so(world):
    world.push.channel = False
    item = await mail_item(world)
    await put(world, item, said("urgent", world.now, critical=True))
    world.mail_ok = False
    await world.run(local(12))
    assert world.push.sends == [] and await world.lines() == []
    status = await world.sender.status(world.now)
    assert (status["mode"], status["why"], status["queue"]) == ("on", [NO_CHANNEL], {"waiting": 2})
    ((name, pushed),) = [(a["collector"], a["pushed"]) for a in status["alarms"]]
    assert (name, pushed) == ("mail", False)
    world.push.channel = True
    await world.run(local(12, 2))
    assert [x.split(" for ")[0] for _, x in world.told()] == ["urgent", "No news from mail"]
    status = await world.sender.status(world.now)
    assert status["why"] == [] and status["alarms"][0]["pushed"] is True


async def test_a_hub_without_an_owner_does_not_crash(db):
    async with db.write() as c:
        await c.execute("DELETE FROM presence WHERE agent_id='ayman'")
        await c.execute("DELETE FROM agents WHERE id='ayman'")
    w = World(db, FakePush(local(10)), local(10))
    await w.watch()
    w.events.append(Ev("e", local(12), critical=True))
    await w.run(local(13))
    assert w.push.phone == [] and w.push.held == {}


async def test_the_channel_is_his_own_wake_read_at_every_call(db):
    urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        urls.append(str(req.url))
        return httpx.Response(200)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    push = NtfyPush(db, POLICY, http=http, resolver=public_dns)
    for wake in (None, {"type": "none"}, {"type": "email", "target": {"url": TOPIC}}):
        await set_wake(db, wake)
        assert not await push.ready()
    await set_wake(db, WAKE)
    assert await push.ready()
    await push.send("i1", "x", None, False)
    await set_wake(db, {"type": "ntfy", "target": {"url": f"{TOPIC}-2"}})
    await push.send("i2", "x", None, False)
    assert urls == [f"{TOPIC}/i1", f"{TOPIC}-2/i2"]


# ---- mail
def mail(at, n="g1", kind="mail", title="Quarterly plan", **more) -> store.Seen:
    return store.Seen(
        kind=kind, aliases=(("gmail", n),), seen_at=at, title=title, outside=True, **more
    )


@pytest.mark.parametrize("titles", [True, False])
@pytest.mark.parametrize("kind", ["mail", "forwarded"])
async def test_mail_from_his_critical_list_is_told_at_once(db, kind, titles):
    now = local(3)  # in his quiet hours
    w = World(db, FakePush(now), now, titles=titles)
    for _ in range(2):  # read twice, told once
        await w.see(mail(now, kind=kind, severity="critical"))
    await w.run(local(3, 30))
    text = "Mail from someone on your critical list"
    text += ": Quarterly plan" if titles else ", on the hub"
    assert w.told() == [(now, text)]


async def test_mail_from_a_named_person_and_a_forwarded_one_are_digest_lines(world):
    await world.see(mail(world.now))
    await world.see(mail(world.now, "g2", "forwarded", title=""))
    await world.run(local(19))
    assert world.told() == [
        (
            local(18),
            await world.digest("Mail from someone on your lists: Quarterly plan", "Forwarded mail"),
        )
    ]


# ---- the board
async def test_outside_is_raised_by_any_source_and_never_lowered(world):
    async def outside() -> int:
        (item,) = await world.items()
        return item["outside"]

    e = Ev("e", local(15))
    ical = e.seen().aliases[1]
    await world.see(e.seen())
    assert await outside() == 0
    invitation = store.Seen(
        kind="mail", aliases=(ical, ("gmail", "g1")), seen_at=local(9), outside=True
    )
    await world.see(invitation)
    assert await outside() == 1
    await world.see(e.seen())
    assert await outside() == 1


async def test_a_thing_nobody_touched_for_14_days_is_closed_with_one_line(world):
    a, b = [(await world.see(mail(world.now, n, title=n))).item_id or "" for n in ("ga", "gb")]
    await world.see(Ev("e", local(15, day=28)).seen())  # it has a time: not idle
    await world.run(local(19))
    before = len(world.told())

    async def purge() -> list[str]:
        async with world.db.write() as c:
            await store.purge(c, world.now, tell=world.sender.idle)
        rows = await world.db.fetchall("SELECT id FROM items WHERE outcome=?", (store.IDLE,))
        return [r["id"] for r in rows]

    world.now = local(10, day=20)
    async with world.db.write() as c:
        await store.note(c, b, "alpha", {"report": "working on it"}, world.now)  # touched
    world.now = local(9, day=24)
    assert await purge() == []
    world.now = local(11, day=24)
    async with world.db.write() as c:
        await store.purge(c, world.now)
    assert (await world.items())[0]["state"] == "open"  # not without telling him
    assert await purge() == [a] and await purge() == [a]
    world.calendar_ok = False
    async with world.db.write() as c:
        await store.collector_off(c, "calendar")
    await world.run(local(19, day=24))
    assert world.told()[before:] == [
        (local(18, day=24), await world.digest("Closed, no action in 14 days: ga"))
    ]


def test_the_digest_line_of_a_nameless_thing():
    from tests.items.test_plan import CALL, NOW, TZ, replace

    n = plan.idle(replace(CALL, kind="recording", title=None, start_at=None), NOW, TZ)
    assert n.text == "Closed, no action in 14 days: a call recording" and n.cls == "digest"
