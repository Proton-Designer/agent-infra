# ruff: noqa: F811
"""Which machines are meant to run all the time, and what the hub says when one goes quiet: an outage for those, a state on the page
for every other one. And the hub's own absence, which it can only tell afterwards."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from hub.delivery import digest, unread
from hub.machines import service, vitals
from hub.messages import attention, system_posts
from tests.console.test_console import login
from tests.delivery.conftest import add_message
from tests.machines.test_client_only import row, widget
from tests.machines.test_machines import METRICS, put
from tests.machines.test_vitals import NOW, State, alerts, put_metrics, report, run, svc_alerts

pytestmark = pytest.mark.asyncio
NIGHT = datetime(2026, 12, 18, 8, 29, tzinfo=UTC)  # 02:29 in Chicago
NOON = NIGHT.replace(hour=18)


@pytest.fixture
def on(hub):
    attention.configure(True, 8, "23:00-07:00", "America/Chicago", per_source=8)
    yield hub
    attention.configure(False, 8, "23:00-07:00", "America/Chicago")


async def pushes(hub, at: datetime) -> list[str]:
    """What rings him now, of everything not judged yet."""
    new = await hub.db.fetchall(
        "SELECT seq, subject_key FROM attention_items WHERE state='new' ORDER BY seq"
    )
    return [r["subject_key"] for r in new if await attention.judge(hub.db, r["seq"], at)]


async def system_lines(hub, room: str) -> list[str]:
    rows = await hub.db.fetchall(
        "SELECT body FROM messages WHERE kind='system' AND room_id=? ORDER BY seq", (room,)
    )
    return [r["body"] for r in rows]


@pytest.mark.parametrize("host", ["macbook", "new-laptop"])
async def test_a_machine_that_may_sleep_is_never_an_outage(on, host):
    """The recorded shape: a night of one-minute wakes, an hour apart. A machine nobody declared is treated the same."""
    for k in range(8):
        wake = NIGHT + timedelta(minutes=61 * k)
        await report(on, host, wake)
        for m in range(0, 61, 4):
            await run(on, wake + timedelta(minutes=m, seconds=30))
    assert await alerts(on) == [] and await pushes(on, NIGHT) == []


async def test_a_machine_remembered_as_silent_before_it_was_allowed_to_sleep_is_forgotten_in_silence(on):  # fmt: skip
    await vitals._remember(on.db, "macbook", "x")
    await report(on, "macbook", NOW)
    await run(on, NOW)
    assert await alerts(on) == []
    assert not await on.db.fetchone("SELECT 1 FROM hub_state WHERE key LIKE 'machine_silent:%'")


async def test_the_page_says_asleep_for_one_and_offline_for_the_other(hub):
    for host in ("macbook", "mini"):
        assert (await put(hub, hub.h(hub.admin), host=host, metrics=METRICS)).status_code == 200
    async with hub.db.write() as c:
        await c.execute("UPDATE machines SET last_report_at='2026-01-02T18:00:00.000Z'")
    _, popover = await widget(hub)
    assert "Asleep or away since Jan 2" in popover
    assert "This machine may sleep: nothing is wrong." in popover
    html = (await (await login(hub)).get("/dashboard/fragments/machines")).text
    mini = html.split('<template data-for="mini">')[1].split("</template>")[0]
    assert "Offline · last seen" in mini and "may sleep" not in mini
    assert (await row(hub, "macbook"))["always_on"] is False


@pytest.mark.parametrize("at,minutes", [(NOON, 6), (NIGHT, 61)])
async def test_the_hubs_own_machine_is_told_with_what_is_true(on, at, minutes):
    await report(on, "mini", at - timedelta(minutes=minutes))
    await run(on, at)
    assert await pushes(on, at) == ["machine:mini"]  # a real outage: at night too
    (mine,), (ops,) = [await system_lines(on, r) for r in (system_posts.OWNER_ROOM, "room-ops")]
    assert "Mac mini" in mine and "The machine itself is up" in mine and "asleep" not in mine
    assert "mini" in ops


async def test_a_short_silence_at_night_wakes_nobody_and_a_lasting_one_does(on):
    """Five minutes is for the day. In his quiet hours it takes an hour, as it did before there was a list of always-on machines."""
    await report(on, "mini", NIGHT - timedelta(minutes=6))
    for m in (0, 20, 53):
        await run(on, NIGHT + timedelta(minutes=m))
    assert await alerts(on) == []
    await run(on, NIGHT + timedelta(minutes=55))
    assert await pushes(on, NIGHT) == ["machine:mini"]
    # and a silence that began in the night is told when the day begins
    await vitals._forget(on.db, "mini")
    await vitals._delete(on.db, "told:machine:mini")
    morning = NIGHT.replace(hour=13, minute=0)  # 07:00
    await report(on, "mini", morning - timedelta(minutes=6))
    await run(on, morning)
    assert len(await alerts(on)) == 4


async def test_another_always_on_machine_is_named_and_may_be_off(on, monkeypatch):
    monkeypatch.setattr(service, "ALWAYS_ON", frozenset({"mini", "studio"}), raising=False)
    await report(on, "studio", NOON - timedelta(minutes=6))
    await run(on, NOON)
    (mine,) = await system_lines(on, system_posts.OWNER_ROOM)
    assert mine.startswith("studio has sent no health report for 6 minutes") and "it is off" in mine


@pytest.mark.parametrize("host,rings", [("mini", True), ("macbook", False)])
async def test_only_an_always_on_machines_service_or_overload_rings_at_night(on, host, rings):
    await vitals._tell(on.db, None, host, "service_down", "a line", ["hub-node"])
    await service._tell_owner(on.db, None, host, "Load 90.")
    got = await pushes(on, NIGHT)
    assert got == ([f"service:{host}:hub-node", f"overload:{host}"] if rings else [])


async def test_an_overload_that_comes_and_goes_all_night_rings_once(on):
    """The supervisor ends its alert at the first dip, so a load around the limit is a new alert every few minutes."""
    rang = []
    for n in range(20):  # 7 hours
        await service._tell_owner(on.db, None, "mini", "Load 90.")
        rang += await pushes(on, NIGHT + timedelta(minutes=21 * n))
    assert rang == ["overload:mini"]
    await service._tell_owner(on.db, None, "mini", "Load 90.")  # hours of quiet, then again: news
    assert await pushes(on, NIGHT + timedelta(hours=10)) == ["overload:mini"]


async def test_a_lasting_alarm_is_in_the_digest_until_it_ends(hub):
    bad = {**METRICS, "alert": "Load 147 on 12 cores."}
    await put(hub, hub.h(hub.admin), host="mini", metrics=bad)
    async with hub.db.write() as c:
        await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('service_down:mini:neo4j', 'told:1', 'x')")  # fmt: skip
    text = (await digest.build(hub.db))["text"]
    assert "Still going on: neo4j down on Mac mini; Mac mini overloaded since" in text
    async with hub.db.write() as c:
        await c.execute("DELETE FROM hub_state WHERE key LIKE 'service_down:%'")
    await put(hub, hub.h(hub.admin), host="mini", metrics=METRICS)
    assert "Still going on" not in (await digest.build(hub.db))["text"]


async def test_an_overload_notice_that_failed_is_tried_again(hub, monkeypatch):
    real = system_posts.notify_owner

    async def boom(*a, **kw):
        raise RuntimeError("no notice")

    bad = {**METRICS, "alert": "Load 147 on 12 cores."}
    monkeypatch.setattr(system_posts, "notify_owner", boom)
    with pytest.raises(RuntimeError):
        await put(hub, hub.h(hub.admin), host="mini", metrics=bad)
    monkeypatch.setattr(system_posts, "notify_owner", real)
    for _ in range(2):
        await put(hub, hub.h(hub.admin), host="mini", metrics=bad)
    assert len(await system_lines(hub, system_posts.OWNER_ROOM)) == 1


# ----- the hub's own absence
@pytest.mark.parametrize("how", ["the hub was off", "its machine slept and the hub kept its process"])  # fmt: skip
async def test_the_hub_says_afterwards_that_it_was_away_and_accuses_nobody(on, monkeypatch, how):
    state, back = State(on.db), NOW + timedelta(hours=5)
    monkeypatch.setattr(vitals, "_started", NOW - timedelta(days=1))
    await report(on, "mini", NOW)
    await vitals.gap(on.db, state, NOW)
    if how == "the hub was off":
        monkeypatch.setattr(vitals, "_started", back - timedelta(seconds=60))
    for s in (0, 60):  # nobody has reported yet
        await vitals.gap(on.db, state, back + timedelta(seconds=s))
        await vitals.sweep(on.db, state, back + timedelta(seconds=s))
        await vitals.sweep_services(on.db, state, back + timedelta(seconds=s))
    (line,) = await system_lines(on, "room-ops")
    end = "10:59 AM" if how == "the hub was off" else "11:00 AM"
    assert "The hub was away" in line and "6:00 AM CT to " in line and end in line
    assert await pushes(on, NOW) == [] and await system_lines(on, system_posts.OWNER_ROOM) == []
    # the grace ends: an always-on machine that did not come back is told then
    await vitals.gap(on.db, state, back + timedelta(seconds=180))
    await vitals.sweep(on.db, state, back + timedelta(seconds=180))
    assert await pushes(on, NOW) == ["machine:mini"]


async def test_a_deploy_and_a_first_start_are_not_an_absence(hub, monkeypatch):
    monkeypatch.setattr(vitals, "_started", NOW - timedelta(minutes=1))
    await vitals.gap(hub.db, State(hub.db), NOW)  # the very first look
    monkeypatch.setattr(vitals, "_started", NOW + timedelta(minutes=4))
    await vitals.gap(hub.db, State(hub.db), NOW + timedelta(minutes=5, seconds=30))
    assert await system_lines(hub, "room-ops") == []


async def test_a_sweep_that_keeps_failing_is_not_an_absence_of_the_hub(hub, monkeypatch):
    """The steps before it may raise for an hour: the hub was there all the time, and says nothing false in #ops."""
    from hub.teams import sweep

    async def boom(*a, **kw):
        raise RuntimeError("the first step fails")

    monkeypatch.setattr(sweep.delivery, "sweep", boom)
    seen = []

    async def gap(db, state, at=None):
        seen.append(1)

    monkeypatch.setattr(vitals, "gap", gap)
    with pytest.raises(RuntimeError):
        await sweep.sweep_once(State(hub.db))
    assert seen == [1]


async def test_a_service_that_was_down_before_the_absence_is_not_told_on_old_news(hub, monkeypatch):
    """`seen` before the gap and the first look after it are hours apart: that is not five minutes of evidence."""
    state = State(hub.db)
    monkeypatch.setattr(vitals, "_started", NOW - timedelta(days=1))
    await put_metrics(hub, "mini", ["neo4j"], NOW)
    await vitals.gap(hub.db, state, NOW)
    await vitals.sweep_services(hub.db, state, NOW)
    back = NOW + timedelta(hours=5)
    await put_metrics(hub, "mini", ["neo4j"], back)  # everything is still starting
    await vitals.gap(hub.db, state, back)
    await vitals.sweep_services(hub.db, state, back)
    assert await svc_alerts(hub) == []


# ----- agents on a machine that is away
async def unread_on(hub, host: str, agents: tuple[str, ...], at: datetime, sender="peer") -> None:
    if sender == "peer":
        await hub.make(sender, scopes=["hub:read", "hub:send"])
    for a in agents:
        await hub.make(a, scopes=["hub:read", "hub:send"])
        async with hub.db.write() as c:
            await c.execute("UPDATE agents SET machine=? WHERE id=?", (host, a))
            room = await system_posts._ensure_dm(c, sender, a)
        _, seq = await add_message(hub, sender, room=room, body="x")
        async with hub.db.write() as c:
            await c.execute(
                "UPDATE messages SET created_at=? WHERE seq=?", (attention._iso(at), seq)
            )


@pytest.mark.parametrize("host", ["macbook", "mini"])
async def test_agents_on_a_machine_that_is_away_are_one_push_that_names_it(on, host):
    now = datetime.now(UTC)
    await report(on, host, now - timedelta(minutes=61))
    await unread_on(on, host, ("mb1", "mb2", "mb3"), now - timedelta(minutes=20))
    await unread.sweep(on.db, None, unread.Config(alarm="on"), now)
    await run(on, now)
    noon = now.replace(hour=18, minute=0)  # awake, whatever the hour of this test run
    if noon < now:
        noon += timedelta(days=1)
    got = await pushes(on, noon)
    assert len([g for g in got if not g.startswith("machine:")]) == 1, got
    first = (await system_lines(on, system_posts.OWNER_ROOM))[0]
    name = {
        "macbook": "MacBook, which has been asleep",
        "mini": "Mac mini, whose team supervisor has been silent",
    }
    assert name[host] in first


async def test_agents_on_a_machine_that_is_awake_are_told_one_by_one(on):
    """Control: a supervisor that reports, or another agent alive there, means the machine is not the reason."""
    now = datetime.now(UTC)
    await report(on, "macbook", now - timedelta(minutes=61))
    await unread_on(on, "macbook", ("mb1", "mb2"), now - timedelta(minutes=20))
    await on.make("alive", scopes=["hub:read"])
    async with on.db.write() as c:
        await c.execute("UPDATE agents SET machine='macbook' WHERE id='alive'")
        await c.execute(
            "INSERT OR REPLACE INTO presence(agent_id, status, heartbeat_at, connected) VALUES ('alive','busy',?,1)",
            (attention._iso(now),),
        )
    await unread.sweep(on.db, None, unread.Config(alarm="on"), now)
    noon = now.replace(hour=18, minute=0) + timedelta(days=1)
    assert len(await pushes(on, noon)) == 2
    assert not any("MacBook" in t for t in await system_lines(on, system_posts.OWNER_ROOM))


async def test_his_own_unread_message_still_rings_at_night_behind_a_queued_one(on):
    """Another agent's mail to that machine waits for the morning. His own does not wait, so the queued line has not told him."""
    now = datetime.now(UTC)
    await report(on, "macbook", now - timedelta(minutes=61))
    await unread_on(on, "macbook", ("mb1",), now - timedelta(minutes=20))
    await unread_on(on, "macbook", ("mb2",), now - timedelta(minutes=20), sender="ayman")
    await unread.sweep(on.db, None, unread.Config(alarm="on"), now)
    night = now.replace(hour=8, minute=0) + timedelta(days=1)
    got = await pushes(on, night)
    assert len(got) == 1 and got[0].startswith("unread:mb2:")
    assert not await attention.release(on.db, night.replace(hour=14))  # the same event: not again
