"""The sender on its own: modes, the limit per revision, the digest, answers, races, and the ntfy client (no network)."""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import httpx
import pytest

from hub import clockguard
from hub.delivery.wake import NtfyPush, WakePolicy
from hub.items import sender as sender_mod
from hub.items import store
from hub.items.plan import Notice
from hub.items.push import PushError, Unreachable
from tests.items.conftest import QUIET_ID, Ev, FakePush, World, flight, local

MIN = timedelta(minutes=1)


async def set_mode(world: World, mode: str) -> None:
    async with world.db.write() as c:
        await c.execute(
            "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES ('items_sender_mode',?,'x','test')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (mode,),
        )


def said(text: str, now, purpose: str = "result", slot: str = "", critical: bool = False) -> Notice:
    return Notice(purpose, slot, text, "now", critical, now, now + timedelta(hours=24))


async def mail_item(world: World, n: str = "g1") -> str:
    """A thing out of the mailbox that brings no notice of its own."""
    got = await world.see(store.Seen(kind="recording", aliases=(("gmail", n),), seen_at=world.now))
    assert got.item_id
    return got.item_id


async def put(world: World, item_id: str, notice: Notice) -> None:
    async with world.db.write() as c:
        await world.sender.put(c, item_id, notice, world.now)


async def states(world: World) -> list[str]:
    return [r["state"] for r in await world.rows()]


# ---- modes
async def test_off_is_the_default_and_plans_nothing(db):
    from hub.items.sender import Config, Sender

    now = local(10)
    assert await Sender(db, FakePush(now), Config()).mode() == "off"
    w = World(db, FakePush(now), now, mode="off")
    await w.watch()
    w.events.append(Ev("e", local(12), critical=True))
    await w.run(local(13))
    assert len(await w.items()) == 1  # the board fills, nobody is told
    assert await w.rows() == [] and w.push.phone == [] and w.push.held == {}


async def test_shadow_writes_rows_and_nothing_leaves(db):
    now = local(10)
    w = World(db, FakePush(now), now, mode="shadow")
    await w.watch()
    w.events.append(Ev("e", local(12), critical=True))
    await w.run(local(11, 30))
    w.mail_ok = False
    await w.run(local(13))
    assert set(await states(w)) == {"shadow"} and len(await w.rows()) == 3  # 2 slots, 1 alarm
    assert (w.push.sends, w.push.phone, w.push.held) == ([], [], {})


async def test_switched_on_during_an_outage_the_alarm_is_told(db):
    now = local(10)
    w = World(db, FakePush(now), now, mode="shadow")
    await w.watch()
    await w.run(local(11))
    w.mail_ok = False
    await w.run(local(12))
    await set_mode(w, "on")
    await w.run(local(13))
    assert [(t, x.split(" for ")[0]) for t, x in w.told()] == [(local(12), "No news from mail")]


async def test_a_bad_mode_setting_is_off(db):
    from hub.items.sender import Config, Sender

    assert await Sender(db, FakePush(local(10)), Config(mode="yes")).mode() == "off"


@pytest.mark.parametrize("mode", ["off", "shadow"])
async def test_switched_off_withdraws_and_switched_on_again_reminds(world, mode):
    world.events += [Ev("a", local(12), critical=True), Ev("b", local(18), critical=True)]
    await world.run(local(10, 5))
    assert QUIET_ID in world.push.held and len(world.push.held) == 5
    await set_mode(world, mode)
    await world.run(local(13))
    assert world.push.held == {} and world.push.phone == []
    await set_mode(world, "on")
    await world.run(local(19))
    assert [t for t, _ in world.told()] == [local(17), local(17, 45)]  # what is past stays past


# ---- the queue
async def test_a_third_push_about_one_revision_goes_to_the_digest(world):
    item_id = await mail_item(world)
    for n in ("one", "two", "three"):
        await put(world, item_id, said(n, world.now, slot=n))
        await put(world, item_id, said(n, world.now, slot=n))  # the same one twice is one
    await world.run(local(19))
    assert world.told() == [
        (local(10), "one"),
        (local(10), "two"),
        (local(18), await world.digest("three")),
    ]


async def test_the_digest_is_one_push(world):
    for i in range(12):
        item_id = await mail_item(world, f"g{i}")
        n = said(f"thing {i}", world.now)
        await put(
            world, item_id, Notice("result", "", n.text, "digest", False, local(18), n.expires_at)
        )
    await world.run(local(20))
    ((at, text),) = world.told()
    assert at == local(18)
    assert text.startswith(await world.digest("thing 0", "thing 1") + "\n") and text.endswith(
        "and 2 more on the hub"
    )
    # his own line on the hub holds all of them
    ((_, line),) = await world.lines()
    assert line == await world.digest(*(f"thing {i}" for i in range(12)))


async def test_what_one_digest_cannot_hold_is_in_the_next(world):
    for i in range(5):
        item_id = await mail_item(world, f"g{i}")
        n = said(f"thing {i} " + "x" * 2500, world.now)
        await put(
            world, item_id, Notice("result", "", n.text, "digest", False, local(18), n.expires_at)
        )
    await world.run(local(8, 5, day=11))
    lines = [text for _, text in await world.lines()]
    assert len(lines) == 2 and all(len(x) <= 8000 for x in lines)
    assert [sum(f"thing {i} " in x for x in lines) for i in range(5)] == [1] * 5


async def test_a_candidate_is_never_pushed(world):
    got = await world.see(store.Seen(kind="report", aliases=(), seen_at=world.now, title="x"))
    assert got.item_id
    await put(world, got.item_id, said("someone says so", world.now, critical=True))
    assert await world.rows() == []


async def test_told_revision_follows_what_was_pushed(world):
    world.mail += [
        (local(10, 5), flight(local(10, 5), "C40", start=local(20))),
        (local(11), flight(local(11), "C42")),
    ]
    await world.run(local(10, 30))
    assert [(r["revision"], r["told_revision"]) for r in await world.items()] == [(1, 0)]
    await world.run(local(11, 30))
    assert [(r["revision"], r["told_revision"]) for r in await world.items()] == [(2, 2)]


async def test_an_ordinary_push_held_up_into_the_quiet_hours_waits_for_morning(world):
    world.now = local(22, 50)
    await world.run(local(22, 55))
    world.push.down = True
    await put(world, await mail_item(world), said("hello", world.now))
    await world.run(local(23, 30))
    world.push.down = False
    await world.run(local(8, day=11))
    assert world.told() == [(local(7, day=11), "hello")]


async def test_given_up_after_three_hours_and_visible(world):
    world.push.down = True
    await put(world, await mail_item(world), said("hello", world.now))
    await world.run(local(17))
    (row,) = [r for r in await world.rows() if r["purpose"] == "result"]
    assert (row["state"], row["attempts"], row["last_error"]) == ("failed", 40, "http_error")


async def test_expired_is_never_sent_late(world):
    world.push.down = True
    item_id = await mail_item(world)
    soon = Notice("result", "", "x", "now", True, world.now, world.now + 5 * MIN)
    await put(world, item_id, soon)
    await world.run(local(10, 20))
    world.push.down = False
    await world.run(local(12))
    assert world.told() == [] and "expired" in await states(world)


@pytest.mark.parametrize("held", [True, False])
async def test_a_jumped_clock_expires_no_queued_alert(world, monkeypatch, held):
    async def holds() -> bool:
        return held

    monkeypatch.setattr(clockguard, "holds", holds)
    item_id = await mail_item(world)
    await put(
        world, item_id, Notice("result", "", "x", "now", True, world.now, world.now + 5 * MIN)
    )
    await world.sender.drain(world.now + 10 * MIN)  # past its time, and still waiting
    assert ("expired" in await states(world)) is not held


async def test_change_that_lands_while_its_push_is_under_way_is_withdrawn(world):
    """The row is canceled between the two commits of a send: what the push service then holds must not arrive."""
    world.events.append(Ev("e", local(15), critical=True))
    real = world.push.send

    async def slow(push_id, text, at, critical):
        await real(push_id, text, at, critical)
        if push_id != QUIET_ID and world.events:
            world.events.clear()
            await world._calendar()  # the call is gone from the calendar right now

    world.push.send = slow
    await world.run(local(16))
    assert [x for _, x in world.told()] == ["Cancelled: Wed Feb 10 3:00 PM Blue Kite call"]


@pytest.mark.parametrize("button", ["got_it", "duplicate", "wrong"])
async def test_an_answer_ends_the_repeats_and_is_counted(world, button):
    world.answers = False
    item_id = await mail_item(world)
    await put(world, item_id, said("urgent", world.now, critical=True))
    await world.run(local(10, 2))
    await world.sender.ack(item_id, button, world.now)
    await world.run(local(19))
    assert len(world.told()) == 1
    counted = await world.db.fetchone(
        "SELECT COUNT(*) AS n FROM item_outbox WHERE ack=?", (button,)
    )
    assert counted and counted["n"] == 1
    last = (await world.rows("SELECT what FROM item_changes ORDER BY id DESC LIMIT 1"))[0]
    assert json.loads(last["what"]) == {"ack": button}


async def test_unknown_button_raises(world):
    with pytest.raises(ValueError):
        await world.sender.ack(await mail_item(world), "maybe", world.now)


async def test_after_stop_a_critical_push_is_not_repeated(world):
    world.answers = False
    await put(world, await mail_item(world), said("urgent", world.now, critical=True))
    await world.run(local(10, 2))
    await world.sender.stop(world.now)
    await world.run(local(19))
    assert len(world.told()) == 1


async def test_a_collector_that_never_worked_raises_its_alarm(world):
    await world.watch("files")
    await world.run(local(11))
    assert [x.split(" for ")[0] for _, x in world.told()] == ["No news from files"]
    async with world.db.write() as c:
        await store.collector_off(c, "files")
    await world.run(local(13))
    assert len(world.told()) == 1


async def test_no_collector_no_quiet_push(db):
    now = local(10)
    w = World(db, FakePush(now), now)
    await w.run(local(11))
    assert w.push.held == {} and w.push.phone == []


# ---- ntfy
URL = "https://ntfy.example.test/topic-1"
POLICY = WakePolicy.from_lists(["ntfy.example.test"], ["ntfy-token"])


def ntfy(answer, *, target=None, policy=POLICY, addrs=("93.184.216.34",), secret="tk_x"):  # noqa: S107
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return answer if isinstance(answer, httpx.Response) else answer(request)

    async def resolver(_host: str) -> list[str]:
        return list(addrs)

    push = NtfyPush(
        None,  # type: ignore[arg-type]  not read: the target is given
        policy,
        target=target or {"url": URL},
        http=httpx.AsyncClient(transport=httpx.MockTransport(handle)),
        secret_reader=lambda _item: secret,
        resolver=resolver,
    )
    return push, calls


async def test_ntfy_send_and_cancel():
    push, calls = ntfy(httpx.Response(200), target={"url": URL, "token_item": "ntfy-token"})
    at = local(15)
    await push.send("i1", "3:00 PM call é", at, True)
    await push.send("i2", "x", None, False)
    await push.cancel("i1")
    a, b, c = calls
    assert (a.method, str(a.url), a.content.decode()) == ("POST", f"{URL}/i1", "3:00 PM call é")
    assert (a.headers["At"], a.headers["Priority"]) == (str(int(at.timestamp())), "high")
    assert a.headers["Authorization"] == "Bearer tk_x"
    assert "At" not in b.headers and b.headers["Priority"] == "default"
    assert (c.method, str(c.url)) == ("DELETE", f"{URL}/i1")


async def test_ntfy_find():
    lines = [
        {"id": "a", "event": "open"},
        {"id": "b", "event": "message", "message": "a wake of the hub"},
        {"id": "c", "event": "message", "sequence_id": "i1"},
        {"id": "d", "event": "message_delete", "sequence_id": "i2"},
    ]
    push, calls = ntfy(httpx.Response(200, text="\n".join(map(json.dumps, lines))))
    assert await push.find("i1") is True
    assert await push.find("i2") is False
    assert str(calls[0].url) == f"{URL}/json?poll=1&sched=1"
    cut = httpx.Response(200, text=json.dumps(lines[1]), headers={"X-Messages-Truncated": "1"})
    push, _ = ntfy(cut)
    with pytest.raises(PushError, match="replay_cut"):
        await push.find("i1")
    push, _ = ntfy(httpx.Response(200, text="<html>"))
    with pytest.raises(PushError, match="bad_answer"):
        await push.find("i1")


@pytest.mark.parametrize(
    ("kw", "code"),
    [
        (dict(policy=WakePolicy()), "bad_target"),
        (dict(target={"url": URL, "token_item": "other"}), "bad_target"),
        (dict(addrs=("10.0.0.1",)), "blocked_address"),
        (dict(addrs=()), "blocked_address"),
        (dict(target={"url": URL, "token_item": "ntfy-token"}, secret=None), "no_token"),
    ],
    ids=["host", "item", "private", "nowhere", "token"],
)
async def test_ntfy_refuses_before_anything_leaves(kw, code):
    push, calls = ntfy(httpx.Response(200), **kw)
    with pytest.raises(PushError, match=code):
        await push.send("i1", "x", None, False)
    assert calls == []


async def test_ntfy_errors_are_short_codes():
    push, _ = ntfy(httpx.Response(429))
    with pytest.raises(PushError, match="^http_429$"):
        await push.send("i1", "x", None, False)

    def dead(_request):
        raise httpx.ConnectTimeout(URL)

    push, _ = ntfy(dead)
    with pytest.raises(Unreachable, match="^http_error$"):
        await push.cancel("i1")
    push, calls = ntfy(httpx.Response(200), target={"url": "http://ntfy.example.test/topic-1"})
    with pytest.raises(PushError, match="^bad_target$"):
        await push.send("i1", "x", None, False)
    assert calls == []


@pytest.mark.parametrize("url", [URL, "https://NTFY.example.test:443/topic-2/"])
async def test_the_topic_is_never_logged(caplog, url):
    push, _ = ntfy(httpx.Response(500), target={"url": url})
    # the logger itself too: another test may have run a main() that sets it to WARNING, and then nothing would be seen
    with caplog.at_level(logging.DEBUG), caplog.at_level(logging.DEBUG, logger="httpx"):
        with pytest.raises(PushError):
            await push.send("i1", "x", None, False)
        logging.getLogger("httpx").info("HTTP Request: GET https://other.example.test/")
    assert "topic-" not in caplog.text and "other.example.test" in caplog.text


def test_push_id_is_fixed_by_the_four_and_fits_a_url():
    a = sender_mod.push_id("i", "reminder", 1, "60")
    assert a == sender_mod.push_id("i", "reminder", 1, "60")
    others = {
        sender_mod.push_id(*k)
        for k in [("j", "reminder", 1, "60"), ("i", "change", 1, "60"), ("i", "reminder", 2, "60")]
    }
    assert a not in others and a.isalnum() and len(a) <= 64
