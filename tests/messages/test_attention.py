# ruff: noqa: F811
"""TASK-244: one dispatcher decides what interrupts Ayman: class from the code path, budget, quiet hours, dedupe."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from hub.delivery import digest, hook_presence
from hub.delivery.wake import WakeDispatcher
from hub.messages import attention, system_posts
from hub.rules import service as rules
from tests.delivery.conftest import add_message, hub  # noqa: F401
from tests.delivery.test_wake import POLICY, public_dns

pytestmark = pytest.mark.asyncio
HUB = Path(__file__).resolve().parents[2] / "hub"
NOON = datetime(2026, 11, 26, 18, 0, tzinfo=UTC)  # 12:00 in Chicago
NIGHT = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)  # 02:00 in Chicago
MORNING = datetime(2026, 11, 26, 13, 1, tzinfo=UTC)  # 07:01


@pytest.fixture
def on(hub, monkeypatch):
    attention.configure(True, 8, "23:00-07:00", "America/Chicago")
    yield hub
    attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def item(hub, cls, subject, now=NOON, deadline=None, text="a line") -> bool:
    async with hub.db.write() as c:
        seq = await system_posts.dispatch_owner(
            c,
            text,
            {"alert": "x"},
            cls=cls,
            subject=subject,
            deadline=deadline,
            at=attention._iso(now),
        )
    assert seq is not None
    return await attention.judge(hub.db, seq, now)


async def states(hub) -> list[str]:
    return [
        r["state"] for r in await hub.db.fetchall("SELECT state FROM attention_items ORDER BY seq")
    ]


async def test_class_and_deadline_decide_whether_it_may_push(on):
    assert await item(on, attention.INTERRUPT, "a")
    assert await item(on, attention.DECISION, "b", deadline="2026-11-27T00:00:00.000Z")
    for cls, subject in (
        (attention.DECISION, "c"),
        (attention.QUESTION, "d"),
        (attention.REPORT, "e"),
        (attention.ACTIVITY, "f"),
    ):
        assert not await item(on, cls, subject), cls
    assert await states(on) == ["pushed", "pushed", "digest", "digest", "digest", "digest"]


async def test_the_ninth_interrupt_of_the_day_is_held_for_the_digest(on):
    got = [
        await item(on, attention.INTERRUPT, f"s{n}", NOON + timedelta(minutes=n)) for n in range(9)
    ]
    assert got == [True] * 8 + [False]
    assert await attention.status(on.db, NOON + timedelta(minutes=10)) == {
        "pushes": 8,
        "budget": 8,
        "quiet": False,
        "held": 1,
    }
    text = (await digest.build(on.db, at=NOON + timedelta(minutes=10)))["text"]
    assert text.endswith("1 more held (over today's push limits).")
    assert await item(on, attention.INTERRUPT, "tomorrow", NOON + timedelta(days=1))


async def test_a_long_queue_wait_uses_up_no_push_and_waits_for_none(on):
    assert await item(on, attention.INTERRUPT, "queue-wait:mini", NOON)
    assert await attention.pushes_today(on.db, NOON) == 0
    for n in range(8):
        assert await item(on, attention.INTERRUPT, f"s{n}", NOON + timedelta(minutes=n))
    assert not await item(on, attention.INTERRUPT, "s9", NOON + timedelta(minutes=9))
    assert await item(on, attention.INTERRUPT, "queue-wait:macbook", NOON + timedelta(minutes=10))


async def test_the_same_subject_within_an_hour_pushes_once_and_the_line_counts(on):
    assert await item(on, attention.INTERRUPT, "same", text="eng2 is stuck")
    for minutes in (5, 50):
        assert not await item(on, attention.INTERRUPT, "same", NOON + timedelta(minutes=minutes))
    first = await on.db.fetchone(
        "SELECT body FROM messages WHERE room_id=? ORDER BY seq LIMIT 1", (system_posts.OWNER_ROOM,)
    )
    assert first["body"] == "eng2 is stuck\n(again 2 more time(s))"
    assert await item(on, attention.INTERRUPT, "same", NOON + timedelta(minutes=70))


async def test_quiet_hours_queue_for_seven_and_a_question_due_before_then_still_pushes(on):
    assert not await item(on, attention.INTERRUPT, "night-1", NIGHT)
    assert not await item(on, attention.INTERRUPT, "night-2", NIGHT)
    assert await item(
        on, attention.QUESTION, "due-soon", NIGHT, deadline="2026-11-26T10:00:00.000Z"
    )  # 04:00
    assert not await item(
        on, attention.QUESTION, "due-later", NIGHT, deadline="2026-11-26T20:00:00.000Z"
    )
    assert await attention.release(on.db, NIGHT) is False
    assert await attention.release(on.db, MORNING) is True
    assert await attention.release(on.db, MORNING) is False  # once
    assert await states(on) == ["pushed"] * 4
    assert (
        await attention.pushes_today(on.db, MORNING) == 2
    )  # the night one, and ONE for everything that waited


async def test_the_wake_dispatcher_rings_him_only_when_the_dispatcher_says_so(on):
    posts = []

    def handler(req):
        posts.append(req)
        return httpx.Response(200)

    wake = {
        "type": "ntfy",
        "min_interval_s": 0,
        "target": {"url": "https://ntfy.example.com/hub-ayman"},
    }
    async with on.db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
    d = WakeDispatcher(
        on.db, on.app.state.notifier, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=lambda: NOON, default_tz="UTC", policy=POLICY, resolver=public_dns,
    )  # fmt: skip
    await on.make("w1")
    room = "dm:ayman:w1"
    async with on.db.write() as c:
        await c.execute("INSERT INTO rooms(id, kind, created_at) VALUES (?, 'dm', 'x')", (room,))
        for a in ("ayman", "w1"):
            await c.execute(
                "INSERT INTO members(room_id, agent_id, joined_at, notify) VALUES (?,?,'x','all')",
                (room, a),
            )
    # an agent's own message, whatever it claims about itself: never a push
    _, seq = await add_message(on, "w1", room=room, body="URGENT")
    async with on.db.write() as c:
        await c.execute(
            "UPDATE messages SET data=? WHERE seq=?",
            ('{"cls":"interrupt","class":"interrupt","urgent":true}', seq),
        )
    await d.on_message(seq)
    assert posts == [] and await states(on) == ["digest"]
    async with on.db.write() as c:
        seq = await system_posts.dispatch_owner(
            c, "needs you", {"alert": "x"}, cls=attention.INTERRUPT, subject="s"
        )
    assert seq is not None
    await d.on_message(seq)
    assert len(posts) == 1 and "needs you" not in posts[0].content.decode()


@pytest.mark.parametrize("source,rings_at_night", [("w1", False), (attention.HUB, True)])
async def test_a_kept_wake_asks_his_quiet_hours_again_when_it_goes(on, source, rings_at_night):
    """NITS-3 probe: judged 22:59:30, kept because he was just seen, sent at 03:00. Only the hub's own alarm may."""
    posts: list[httpx.Request] = []

    def handler(req):
        posts.append(req)
        return httpx.Response(200)

    wake = {
        "type": "ntfy",
        "min_interval_s": 10,
        "target": {"url": "https://ntfy.example.com/hub-ayman"},
    }
    late = NOON.replace(day=27, hour=4, minute=59, second=30)  # 22:59:30 in Chicago
    clock = [late]
    d = WakeDispatcher(
        on.db, on.app.state.notifier, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=lambda: clock[0], default_tz="UTC", policy=POLICY, resolver=public_dns,
    )  # fmt: skip
    async with on.db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
        await c.execute(
            "INSERT OR REPLACE INTO presence(agent_id, status, heartbeat_at, connected) VALUES ('ayman','idle',?,0)",
            (attention._iso(late - timedelta(seconds=20)),),
        )
        seq = await system_posts.dispatch_owner(
            c, "a line", {"alert": "x"}, cls=attention.INTERRUPT, subject="s", source=source
        )
    assert seq is not None
    await d.on_message(seq)
    assert posts == []  # kept: he was seen a moment ago
    clock[0] = late + timedelta(hours=4, minutes=1)  # 03:00
    await d.tick()
    assert len(posts) == int(rings_at_night)
    assert await states(on) == ["pushed" if rings_at_night else "queued"]
    clock[0] = late + timedelta(hours=8, minutes=2)  # 07:01: one ring for what waited
    await d.tick()
    await d.tick()
    assert len(posts) == 1


@pytest.mark.parametrize("then", ["restart", "a newer message", "nothing"])
async def test_a_release_ring_still_waiting_at_the_next_quiet_start_carries_over(on, then):
    """The morning ring waits out the min interval into the next night: its items queue again, whatever happens then."""
    posts: list[httpx.Request] = []

    def handler(req):
        posts.append(req)
        return httpx.Response(200)

    wake = {
        "type": "ntfy",
        "min_interval_s": 86400,
        "target": {"url": "https://ntfy.example.com/hub-ayman"},
    }
    clock = [NIGHT]

    def dispatcher() -> WakeDispatcher:
        return WakeDispatcher(
            on.db, on.app.state.notifier, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            clock=lambda: clock[0], default_tz="UTC", policy=POLICY, resolver=public_dns,
        )  # fmt: skip

    async def say(d: WakeDispatcher, subject: str, source: str, **more) -> None:
        async with on.db.write() as c:
            more.setdefault("cls", attention.INTERRUPT)
            seq = await system_posts.dispatch_owner(
                c, "a line", {"alert": "x"}, subject=subject, source=source, **more
            )
        assert seq is not None
        await d.on_message(seq)

    async with on.db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
    d = dispatcher()
    noon = attention._iso(
        MORNING + timedelta(hours=5)
    )  # gone by before the next night: no reason to ring in it
    await say(d, "at night", "w1", cls=attention.QUESTION, deadline=noon)  # queued
    clock[0] = NIGHT + timedelta(hours=4, minutes=59, seconds=30)  # 06:59:30
    await say(d, "hub alarm", attention.HUB)  # rings: the next ring is a day away at the earliest
    clock[0] = MORNING
    await d.tick()  # released, and waiting out the interval
    assert len(posts) == 1 and await states(on) == ["pushed", "pushed"]
    if then == "a newer message":
        clock[0] = MORNING + timedelta(hours=15)  # 22:01, before the next quiet hours
        await say(d, "evening", "w2")
    clock[0] = NIGHT + timedelta(days=1, hours=4, minutes=59, seconds=40)  # due, in the next night
    await d.tick()
    assert len(posts) == 1 and (await states(on))[0] == "queued", await states(on)
    if then == "restart":
        d = dispatcher()
    clock[0] = MORNING + timedelta(days=1)
    await d.tick()
    await d.tick()
    assert len(posts) == 2 and "queued" not in await states(on)


@pytest.mark.parametrize(
    "cause,meanwhile",
    [("own quiet hours", "restart"), ("min interval", "restart"), ("min interval", "restart, he is connected"),
     ("own quiet hours", "a newer message he reads")],
)  # fmt: skip
async def test_a_release_ring_that_waits_before_its_first_send_is_not_lost(
    on, monkeypatch, cause, meanwhile
):
    """eng1's probe: the items already count as pushed, so the waiting ring must not live in memory only."""
    posts: list[httpx.Request] = []

    def handler(req):
        posts.append(req)
        return httpx.Response(200)

    wake = {
        "type": "ntfy",
        "min_interval_s": 600,
        "target": {"url": "https://ntfy.example.com/hub-ayman"},
    }
    if cause == "own quiet hours":
        wake["quiet_hours"] = {"start": "23:00", "end": "08:00", "tz": "America/Chicago"}
    clock = [NIGHT]

    def dispatcher() -> WakeDispatcher:
        return WakeDispatcher(
            on.db, on.app.state.notifier, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
            clock=lambda: clock[0], default_tz="UTC", policy=POLICY, resolver=public_dns,
        )  # fmt: skip

    async def say(d: WakeDispatcher, subject: str, source: str) -> int:
        async with on.db.write() as c:
            seq = await system_posts.dispatch_owner(
                c, "a line", {"alert": "x"}, cls=attention.INTERRUPT, subject=subject, source=source
            )
        assert seq is not None
        await d.on_message(seq)
        return seq

    async with on.db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
    d = dispatcher()
    await say(d, "at night", "w1")  # queued
    before = 0
    if cause == "min interval":
        clock[0] = NIGHT + timedelta(hours=4, minutes=59, seconds=30)  # 06:59:30
        await say(d, "hub alarm", attention.HUB)
        before = 1
    clock[0] = MORNING
    await d.tick()  # released, and not sent yet
    assert len(posts) == before and "queued" not in await states(on)
    if meanwhile == "a newer message he reads":
        seq = await say(d, "later", "w2")
        async with on.db.write() as c:
            await c.execute("UPDATE members SET last_read_seq=? WHERE agent_id='ayman'", (seq,))
    else:
        d = dispatcher()  # the hub restarts
    if meanwhile == "restart, he is connected":
        monkeypatch.setattr(on.app.state.notifier, "is_listening", lambda agent: True)
    clock[0] = MORNING + timedelta(hours=1, minutes=1)  # 08:02
    await d.tick()
    await d.tick()
    assert len(posts) == before + 1


async def test_a_wake_kept_for_later_is_gated_like_any_other_ring(on):
    """WAKE-LIBRARIAN keeps the wake of a recently seen member: for him only what the dispatcher let through."""
    posts: list[httpx.Request] = []

    def handler(req):
        posts.append(req)
        return httpx.Response(200)

    wake = {
        "type": "ntfy",
        "min_interval_s": 10,
        "target": {"url": "https://ntfy.example.com/hub-ayman"},
    }
    clock = [NOON]
    d = WakeDispatcher(
        on.db, on.app.state.notifier, http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        clock=lambda: clock[0], default_tz="UTC", policy=POLICY, resolver=public_dns,
    )  # fmt: skip

    async def say(subject: str, now: datetime) -> None:
        clock[0] = now
        async with on.db.write() as c:
            await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
            await c.execute(
                "INSERT OR REPLACE INTO presence(agent_id, status, heartbeat_at, connected) VALUES ('ayman','idle',?,0)",
                (attention._iso(now - timedelta(seconds=20)),),
            )
            cls = attention.REPORT if subject.startswith("report") else attention.INTERRUPT
            seq = await system_posts.dispatch_owner(
                c, "a line", {"alert": "x"}, cls=cls, subject=subject
            )
        assert seq is not None
        await d.on_message(seq)

    async def kept() -> int:
        return len(await on.db.fetchall("SELECT 1 FROM wake_held WHERE agent_id='ayman'"))

    await say("report-1", NOON)
    await say("night", NIGHT)  # quiet hours: queued for the one morning ring, not kept here too
    assert posts == [] and await kept() == 0 and await states(on) == ["digest", "queued"]
    await say("urgent", NOON)
    assert posts == [] and await kept() == 1
    clock[0] = NOON + timedelta(seconds=90)
    await (
        d.tick()
    )  # the kept one goes; the night's release ring now waits out the min interval, kept as well
    assert await kept() == 1 and len(posts) == 1
    clock[0] += timedelta(seconds=15)
    await d.tick()
    assert await kept() == 0 and len(posts) == 2
    assert await rules.is_quiet(on.db, "ayman") is False  # so wake_unread is never asked for him


async def test_a_task_waiting_on_him_still_rings_and_so_does_a_permission_prompt_but_not_in_quiet_hours(
    on,
):
    async with on.db.write() as c:
        await attention.record(
            c, 901, attention.QUESTION, "msg:901", None, attention._iso(NOON), ring=True
        )
        await attention.record(
            c, 902, attention.QUESTION, "msg:902", None, attention._iso(NIGHT), ring=True
        )
    assert await attention.judge(on.db, 901, NOON) is True
    assert await attention.judge(on.db, 902, NIGHT) is False
    assert await states(on) == ["pushed", "queued"]


async def test_the_wake_gate_classes_input_required_as_a_question_that_rings(on):
    d = WakeDispatcher(
        on.db, on.app.state.notifier, clock=lambda: NOON, default_tz="UTC", policy=POLICY
    )
    assert (
        await d._owner_may(
            1, {"kind": "task_update", "sender_id": "w1", "data": '{"state": "input_required"}'}
        )
        is True
    )
    assert (
        await d._owner_may(
            2, {"kind": "task_update", "sender_id": "w1", "data": '{"state": "working"}'}
        )
        is False
    )
    assert (
        await d._owner_may(
            3, {"kind": "text", "sender_id": "w1", "data": '{"state": "input_required"}'}
        )
        is False
    )


async def test_the_hub_down_alarm_is_recorded_once_outside_the_budget_and_never_rings_again(
    on, tmp_path
):
    alerts = tmp_path / "alerts"
    alerts.write_text(
        f"{int(NIGHT.timestamp())} hub and brain\nrubbish\n{int(NIGHT.timestamp()) - 10**6} hub\n"
    )
    assert await attention.collect(on.db, None, NOON, alerts=alerts) == 1
    assert await attention.collect(on.db, None, NOON, alerts=alerts) == 0
    row = await on.db.fetchone(
        "SELECT m.body, i.cls, i.state, i.seq FROM attention_items i JOIN messages m ON m.seq=i.seq"
    )
    assert (row["cls"], row["state"]) == ("interrupt", "pushed") and "hub and brain" in row["body"]
    assert (
        await attention.judge(on.db, row["seq"], NOON) is False
    )  # it already rang, in quiet hours
    assert await attention.pushes_today(on.db, NOON) == 0  # the hub's own reserve, not the budget


async def test_a_sentence_the_heartbeat_passed_on_is_recorded_with_its_name_and_time(on, tmp_path):
    alerts, at = tmp_path / "alerts", int(NIGHT.timestamp())
    lines = [
        f"{at} hub",  # the old format still reads
        f"{at + 60} say:database The hub's database is damaged. ",
        f"{at + 120} say:backup The hub's backup has failed twice in a row. ",
        f"{at + 180} say:something-new A word nobody knows yet.",
        f"{at - 10**6} say:backup Long ago.",
        f"{at} say:",
    ]
    alerts.write_text("\n".join(lines) + "\n")
    assert await attention.collect(on.db, None, NOON, alerts=alerts) == 4
    assert await attention.collect(on.db, None, NOON, alerts=alerts) == 0
    rows = await on.db.fetchall(
        "SELECT m.body, m.data, i.state, i.seq, i.pushed_at FROM attention_items i JOIN messages m ON m.seq=i.seq ORDER BY i.pushed_at"
    )
    assert [r["body"] for r in rows][1:] == [
        "The hub's database is damaged.",
        "The hub's backup has failed twice in a row.",
        "A word nobody knows yet.",
    ]
    assert [json.loads(r["data"]).get("name") for r in rows] == [None, "database", "backup", "something-new"]  # fmt: skip
    assert rows[2]["pushed_at"] == attention._iso(NIGHT + timedelta(seconds=120))
    for r in rows:  # it rang already
        assert r["state"] == "pushed" and await attention.judge(on.db, r["seq"], NOON) is False
    # the hub and its database: the hub's own reserve; the two others are pushes of the day
    assert await attention.pushes_today(on.db, NIGHT + timedelta(minutes=5)) == 2


@pytest.mark.parametrize("now, rings", [(NIGHT, False), (NOON, True)], ids=["at night", "by day"])
async def test_a_sentence_handed_to_the_hub_is_there_at_once_and_rings_by_his_rules(
    on, tmp_path, now, rings
):
    alerts, at, tell = tmp_path / "alerts", int(NIGHT.timestamp()), tmp_path / "tell"
    tell.mkdir()
    (tell / f"{at}.keeper-librarian").write_text("The librarian does not answer. \n")
    (tell / "no-time").write_text("Not one of ours.")
    (tell / f"{at}.keeper-resources").write_text("")  # half made: left where it is
    assert await attention.collect(on.db, None, now, alerts=alerts) == 1
    rows = await on.db.fetchall(
        "SELECT m.body, m.data, i.seq, i.pushed_at FROM attention_items i JOIN messages m ON m.seq=i.seq"
    )
    assert [(r["body"], json.loads(r["data"])["name"], r["pushed_at"]) for r in rows] == [
        ("The librarian does not answer.", "keeper-librarian", None)
    ]  # visible at night too, and it has not rung
    assert await attention.judge(on.db, rows[0]["seq"], now) is rings
    assert sorted(f.name for f in tell.iterdir()) == [f"{at}.keeper-resources", "no-time"]
    # the heartbeat sent the same one in that moment, or the file came back: not a second time
    alerts.write_text(f"{at} say:keeper-librarian The librarian does not answer. \n")
    (tell / f"{at}.keeper-librarian").write_text("The librarian does not answer.")
    assert await attention.collect(on.db, None, now, alerts=alerts) == 0
    assert not (tell / f"{at}.keeper-librarian").exists()


async def test_a_handed_sentence_that_could_not_be_stored_stays_for_the_heartbeat(
    on, tmp_path, monkeypatch
):
    (tmp_path / "tell").mkdir()
    left = tmp_path / "tell" / f"{int(NIGHT.timestamp())}.keeper-neo4j"
    left.write_text("The Brain's database does not answer.")

    async def fails(*a, **k):
        raise OSError("no room")

    monkeypatch.setattr(system_posts, "notify_owner", fails)
    with pytest.raises(OSError):
        await attention.collect(on.db, None, NOON, alerts=tmp_path / "alerts")
    assert left.exists()


async def test_a_character_cut_in_half_does_not_stop_the_alarms(on, tmp_path):
    alerts, at = tmp_path / "alerts", int(NIGHT.timestamp())
    alerts.write_bytes(
        f"{at} say:backup The caf".encode() + "é".encode()[:1] + f"\n{at + 60} hub\n".encode()
    )
    assert await attention.collect(on.db, None, NOON, alerts=alerts) == 2


async def test_held_requests_are_told_to_him_without_a_ring(on):
    await on.make("w1")
    async with on.db.write() as c:
        await c.execute(
            "INSERT INTO quota_holds(agent_id, seq, message_id, sender_id, release_at, created_at)"
            " VALUES ('w1', 1, 'm', 'x', '2999-01-01T00:00:00.000Z', 'x')"
        )
    assert await attention.collect(on.db, None, NOON) == 1
    row = await on.db.fetchone("SELECT cls, seq FROM attention_items")
    assert row["cls"] == "report" and await attention.judge(on.db, row["seq"], NOON) is False


async def test_a_waiting_permission_prompt_is_raised_once_naming_the_verified_id(on):
    await on.make("w1")
    async with on.db.write() as c:
        await c.execute("UPDATE agents SET display_name='Jarvis' WHERE id='w1'")
    await hook_presence.record(on.db, "w1", "blocked_permission")
    async with on.db.write() as c:
        await c.execute("UPDATE agent_beacons SET since='2000-01-01T00:00:00.000Z'")
    assert await attention.collect(on.db, None) == 1
    assert await attention.collect(on.db, None) == 0
    row = await on.db.fetchone(
        "SELECT m.body, i.cls FROM attention_items i JOIN messages m ON m.seq=i.seq"
    )
    assert (
        row["body"].startswith("Jarvis (w1) waits on a permission prompt since ")
        and row["cls"] == "question"
    )


async def test_with_the_flag_off_nothing_is_recorded(hub):
    assert attention.ON is False
    async with hub.db.write() as c:
        await system_posts.dispatch_owner(c, "x", {"alert": "x"}, cls=attention.INTERRUPT)
        await system_posts.insert_shared(c, "public_exposure_failed")
    assert await hub.db.fetchone("SELECT 1 FROM attention_items") is None


async def test_the_hubs_own_alarms_never_wait_behind_agents_and_are_still_deduped(on):
    for n in range(8):  # four agents, two each: the whole day's budget
        async with on.db.write() as c:
            at = attention._iso(NOON + timedelta(seconds=n))
            await attention.record(
                c, 700 + n, attention.INTERRUPT, f"s{n}", None, at, source=f"a{n // 2}"
            )
        assert await attention.judge(on.db, 700 + n, NOON + timedelta(seconds=n))
    assert not await item(on, attention.INTERRUPT, "ninth", NOON + timedelta(minutes=1))

    async def alarm(key, now) -> bool:
        async with on.db.write() as c:
            seq = await system_posts.insert_shared(c, key, at=attention._iso(now))
        return await attention.judge(on.db, seq, now)

    assert await alarm("public_exposure_failed", NOON + timedelta(minutes=2))
    assert await alarm("email_bridge_auth", NOON + timedelta(minutes=3))
    assert not await alarm(
        "public_exposure_failed", NOON + timedelta(minutes=4)
    )  # the same one, within the hour
    assert await alarm(
        "public_exposure_failed", NIGHT + timedelta(days=1)
    )  # quiet hours do not silence it
    assert await attention.pushes_today(on.db, NOON + timedelta(minutes=5)) == 8


@pytest.mark.guard
def test_every_ring_of_the_owner_goes_through_the_dispatcher():
    """A new ring (`_note`), or a new wake kept for later, is a new way to interrupt him: it must be gated, then counted here."""
    src = (HUB / "delivery" / "wake.py").read_text()

    def at(what: str) -> list[int]:
        return [m.start() for m in re.finditer(re.escape(what), src)]

    calls, later = at("await self._note("), at("await self._later(")
    assert len(calls) == 3, "a new ring path: gate it with _owner_may (or the release) and count it"
    # 5 holds: signed_out (SIGNED-OUT-HOLD: in _fire_due like busy, after the rules, for an agent whose own hook said so), _later, busy, _keep_waiting (an already gated wake going back to wait; no new ring), and _collect (ROOM-RING-BUNDLE:
    # a room message kept for the trailing ring, called once, checked below to be behind the gate)
    assert len(later) == 2 and len(at("await self._hold(")) == 5, "a new kept wake: see below"
    assert len(at("await self._collect(")) == 1
    on_message, owner_watch, release = calls
    # the room loop: ONE gate, ahead of both ways it can ring him in that pass (kept for later, or now)
    gate = src.index('m["agent_id"] == OWNER_ID and not await self._owner_may(seq, row)')
    assert (
        src.index("for m in members:")
        < gate
        < later[0]
        < at("await self._collect(")[0]
        < on_message
    )
    assert "for m in members" not in src[gate:on_message]
    # the other kept wakes: wake_unread (agents a "No wakes" rule held, never him) and _fire_due (already pending)
    assert src.index("async def wake_unread(") < later[1] < src.index("async def tick(")
    assert "_owner_may(seq, row)" in src[owner_watch - 150 : owner_watch]
    assert "attention.release(" in src[release - 600 : release]
    others = [
        p.name
        for p in HUB.rglob("*.py")
        if p.name != "wake.py"
        and "_note(" in p.read_text()
        and "wake" in p.read_text().lower()
        and "self._note(OWNER" in p.read_text()
    ]
    assert others == []


@pytest.mark.guard
def test_nothing_reaches_the_owner_except_through_dispatch_owner():
    """Every owner line states its class (who may write his system DM at all is test_system_posts' KNOWN_INSERTS, which no
    longer lists the digest); nothing but the gated wake dispatcher
    (and the heartbeat's hub-down alarm, which the hub records) can ring his phone."""
    import ast

    calls, unclassed = 0, []
    for p in HUB.rglob("*.py"):
        text = p.read_text()
        assert "insert_owner" not in text, p
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", ""))
                if name in ("dispatch_owner", "notify_owner"):
                    calls += 1
                    if not any(k.arg in ("cls", None) for k in node.keywords):
                        unclassed.append(f"{p.name}:{node.lineno}")
    assert calls >= 10 and unclassed == []
    pushers = sorted(
        p.relative_to(HUB).as_posix()
        for p in HUB.rglob("*.py")
        if "ntfy" in p.read_text()
        and re.search(r"\bimport httpx\b|\bfrom httpx\b|urllib\.request", p.read_text())
    )
    assert pushers == ["delivery/wake.py"], (
        "a new way to push: it must be gated by the attention dispatcher"
    )
    scripts = sorted(
        p.name for p in (HUB.parent / "scripts").glob("*.sh") if "NTFY" in p.read_text()
    )
    assert scripts == ["heartbeat.sh"]
    text = (HUB.parent / "scripts" / "heartbeat.sh").read_text()
    assert """note_alert() { ( printf '%s\\n' "$1" >>"$STATE/alerts" ) 2>/dev/null; }""" in text
    # each of its rings is written down for the hub, at the latest where the next one begins
    rings = re.split(r'request "\$NTFY_URL"', text)[1:]
    assert len(rings) >= 4 and all('note_alert "$' in after for after in rings)


async def test_a_question_whose_deadline_falls_in_the_night_is_not_put_off(on):
    async with on.db.write() as c:
        seq = await system_posts.dispatch_owner(
            c, "a line", {"alert": "x"}, cls=attention.QUESTION, subject="q", source="w1",
            deadline=attention._iso(NIGHT + timedelta(minutes=30)),
        )  # fmt: skip
    assert seq is not None and await attention.judge(on.db, seq, NIGHT)
    assert not await attention.put_off(on.db, [seq], NIGHT) and await states(on) == ["pushed"]
    assert await attention.put_off(on.db, [], NIGHT)  # the release ring itself: it waits too
    assert not await attention.put_off(on.db, [seq], NOON)
