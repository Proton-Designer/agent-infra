"""The off-site alarm (hub/delivery/deadman.py): what his phone shows when the hub, the Mini, the internet, a loop or the push service
fails, at the live pace of one turn every 30 s."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from hub import alive
from hub.db import migrate
from hub.db.conn import Database
from hub.delivery.deadman import A_DAY, ID, MOVES_A_DAY, NOWHERE, OFF, DeadMan
from hub.delivery.wake import NtfyPush
from hub.items.push import PushError, Unreachable
from hub.messages import attention
from tests.delivery.test_wake import POLICY, public_dns

MIN = timedelta(minutes=1)
TZ = "America/Chicago"


def ct(hour: int, minute: int = 0, day: int = 10) -> datetime:
    """Winter in Chicago: UTC-6."""
    return datetime(2027, 2, day, hour, minute, tzinfo=UTC) + timedelta(hours=6)


@dataclass
class Service:
    """The push service, somewhere else: it goes on when the Mini is off. Every call that reaches it counts."""

    now: datetime
    held: dict[str, tuple[datetime, str]] = field(default_factory=dict)
    phone: list[tuple[datetime, str]] = field(default_factory=list)
    sent: int = 0
    down: bool = False
    lose_answers: bool = False
    refuse: str | None = None
    refuse_cancel: bool = False
    channel: bool = True

    def advance(self, now: datetime) -> None:
        self.now = now
        for pid, (at, text) in list(self.held.items()):
            if at <= now:
                del self.held[pid]
                self.phone.append((at, text))

    async def ready(self) -> bool:
        return self.channel

    async def send(self, push_id: str, text: str, at: datetime | None, critical: bool) -> None:
        assert push_id == ID, "one id"
        if self.down:
            raise Unreachable("http_error")
        self.sent += 1
        if self.refuse:
            raise PushError(self.refuse)
        self.held.pop(push_id, None)
        if at is None:
            self.phone.append((self.now, text))
        else:
            assert timedelta(seconds=10) <= at - self.now <= timedelta(days=3)
            self.held[push_id] = (at, text)
        if self.lose_answers:
            raise Unreachable("http_error")

    async def cancel(self, push_id: str) -> None:
        if self.down:
            raise Unreachable("http_error")
        self.sent += 1
        if self.refuse_cancel:
            raise PushError("http_429")
        self.held.pop(push_id, None)

    async def find(self, push_id: str) -> bool:
        raise AssertionError("not needed")


class Rig:
    def __init__(self, db: Database, now: datetime, on: bool = True) -> None:
        self.db, self.now, self.on = db, now, on
        self.push = Service(now)
        self.up = True
        self.start()

    def start(self) -> None:
        """A new process: nothing in memory."""
        self.alive = alive.Alive(clock=lambda: self.now.timestamp(), wall=lambda: self.now)
        self.loop = self.alive.add("doorbells", 600)
        self.works = True
        self.dead = DeadMan(self.db, self.push, self.alive, on=self.on, tz=TZ)

    async def run(self, until: datetime) -> None:
        while self.now < until:
            self.push.advance(self.now)
            if self.up:
                if self.works:
                    self.alive.beat(self.loop)
                await self.dead.step(self.now)
            self.now += timedelta(seconds=30)

    def told(self) -> list[str]:
        return [text for _, text in self.push.phone]

    async def lines(self) -> list[tuple[str, str]]:
        rows = await self.db.fetchall(
            "SELECT m.body, a.state FROM messages m JOIN attention_items a ON a.seq=m.seq ORDER BY m.seq"
        )
        return [(r["body"], r["state"]) for r in rows]


@pytest.fixture
async def db(tmp_path, monkeypatch) -> AsyncIterator[Database]:
    monkeypatch.setattr(attention, "ON", True)
    d = await Database.open(str(tmp_path / "hub.db"), busy_timeout_ms=100)
    await migrate.migrate(d)
    await migrate.seed(d)
    async with d.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at)"
            " VALUES ('ayman','human','permanent','owner','2026-01-01T00:00:00.000Z')"
        )
    yield d
    await d.close()


@pytest.fixture
async def rig(db) -> Rig:
    return Rig(db, ct(10))


async def test_a_dead_hub_rings_once_after_20_to_35_minutes_and_is_cleared_once(rig):
    """The process died, the Mini is off, the power is out, or the Mac sleeps: from outside it is all the same."""
    await rig.run(ct(11))
    assert rig.told() == []
    rig.up = False
    await rig.run(ct(20))
    [(at, text)] = rig.push.phone
    assert 20 * MIN <= at - ct(11) <= 35 * MIN
    assert text.startswith("No sign of life from the Agent Hub since 10:") and "Mini" in text
    rig.up = True
    rig.start()
    await rig.run(ct(23))
    assert len(rig.told()) == 2 and rig.told()[1].startswith(
        "All clear: the Agent Hub works again."
    )
    assert "to 20:00" in rig.told()[1]
    assert await rig.lines() == [
        (t, "pushed") for t in rig.told()
    ]  # each push is one line, rung already
    assert ID in rig.push.held  # and it is armed again


async def test_the_home_internet_goes_and_comes_back(rig):
    await rig.run(ct(11))
    rig.push.down = True  # the hub runs on and reaches nobody
    await rig.run(ct(14))
    assert len(rig.told()) == 1
    rig.push.down = False
    await rig.run(ct(15))
    assert len(rig.told()) == 2 and rig.told()[1].startswith("All clear")
    assert ID in rig.push.held


async def test_a_quiet_day_costs_96_messages(rig):
    await rig.run(ct(10, day=11))
    assert 90 <= rig.push.sent <= 97 and rig.told() == []


async def test_restarts_and_a_deploy_are_silent_and_send_nothing_more(rig):
    for minute in range(0, 120, 7):
        await rig.run(ct(11) + minute * MIN)
        rig.up = False
        await rig.run(rig.now + 4 * MIN)
        rig.up = True
        rig.start()
    await rig.run(ct(14))
    assert rig.told() == [] and rig.push.sent <= 4 * 4 + 1


async def test_a_hub_that_restarts_every_30_seconds_does_not_send_every_time(rig):
    for _ in range(240):
        rig.start()
        await rig.dead.step(rig.now)
        rig.now += timedelta(seconds=30)
        rig.push.advance(rig.now)
    assert rig.push.sent <= 9 and rig.told() == []


# ---- alive, and not at work
@pytest.mark.parametrize("case", ["full", "unreadable", "ended"])
async def test_the_disk_is_called_full_only_when_it_was_read_and_is(
    rig, tmp_path, monkeypatch, case
):
    """A full disk stops the database too, in the same moment, and the database stands first in the list: the disk is what to say.
    A look at the disk that ended, or could not read it, knows nothing of its room."""
    monkeypatch.setattr(alive, "MIN_FREE", 1 << 62)
    hub = alive.open_hub()
    database = hub.add("database writes", 0.05)
    folder = tmp_path / "not there" if case == "unreadable" else tmp_path
    task = alive.start("free disk space", 0.05, alive._disk(folder, 0.01), repair="disk")
    await asyncio.sleep(0.1)
    if case == "ended":
        task.cancel()
        await asyncio.sleep(0.01)
    late = hub.late()
    assert {p.name for p in late} == {"free disk space", "database writes"}
    text = rig.dead._fault_text(late, rig.now)
    if case == "full":
        assert "disk is nearly full" in text and "Free some space" in text and late[0] != database
    else:
        assert "nearly full" not in text and "Stopped: database writes and 1 more" in text
    task.cancel()


async def test_a_part_that_ended_is_named_beside_a_full_disk_and_one_that_is_only_late_is_not(rig):
    """A late part goes on once there is room. One that ended does not: for it nothing goes on by itself."""
    disk = rig.alive.add("free disk space", 300, repair="disk")
    late = rig.alive.add("database writes", 300)
    disk.short = True
    text = rig.dead._fault_text([disk, late], rig.now)
    assert "disk is nearly full" in text and "it goes on by itself" in text
    assert "database writes" not in text
    gone = [rig.alive.add(name, 600) for name in ("wakes", "rules")]
    for part in gone:
        part.ended = True
    text = rig.dead._fault_text([disk, late, *gone], rig.now)
    assert "disk is nearly full" in text and "Free some space on the Mini." in text
    assert "Stopped as well: wakes, rules." in text
    assert "by itself" not in text and "database writes" not in text


async def test_a_loop_that_stops_is_named_at_once_and_once(rig):
    await rig.run(ct(11))
    rig.works = False
    await rig.run(ct(20))
    [(at, text)] = rig.push.phone
    assert at - ct(11) <= 11 * MIN  # its own 10 minutes
    assert "not all of it works. Stopped: doorbells, since about 10:59" in text
    rig.works = True
    await rig.run(ct(21))
    assert len(rig.told()) == 2 and rig.told()[1].startswith("All clear")
    assert "from about 10:59 to 20:00" in rig.told()[1]


async def test_then_the_hub_dies_too_it_is_still_one_alarm(rig):
    await rig.run(ct(11))
    rig.works = False
    await rig.run(ct(11, 15))
    rig.up = False
    await rig.run(ct(20))
    assert len(rig.told()) == 1


async def test_a_restart_with_the_fault_still_there_gives_no_false_all_clear(rig):
    await rig.run(ct(11))
    rig.works = False
    await rig.run(ct(12))
    rig.start()
    rig.works = False  # nothing is late right after a start, and nothing has been shown to work
    await rig.run(ct(14))
    assert len(rig.told()) == 1


async def test_a_loop_that_comes_and_goes_does_not_ring_every_time(rig):
    await rig.run(ct(11))
    for _ in range(12):
        rig.works = False
        await rig.run(rig.now + 12 * MIN)
        rig.works = True
        await rig.run(rig.now + 3 * MIN)
    assert len(rig.told()) <= 8  # three hours: an alarm an hour at most, and its all-clear


async def test_the_answer_to_a_named_alarm_is_lost(rig):
    await rig.run(ct(11))
    rig.works, rig.push.lose_answers = False, True
    await rig.run(ct(15))
    assert len(rig.told()) == 1 and "doorbells" in rig.told()[0]


async def test_a_named_alarm_that_never_left_is_replaced_by_the_held_message(rig):
    await rig.run(ct(11))
    rig.works, rig.push.down = False, True
    await rig.run(ct(15))
    assert len(rig.told()) == 1 and rig.told()[0].startswith("No sign of life")
    rig.works, rig.push.down = True, False
    await rig.run(ct(16))
    assert len(rig.told()) == 2 and rig.told()[1].startswith("All clear")


# ---- the push service
async def test_lost_answers_do_not_use_up_the_day(rig):
    """ntfy took the message, its answer never came: it was sent again at every turn, 360 times in three hours."""
    await rig.run(ct(11))
    rig.push.sent, rig.push.lose_answers = 0, True
    await rig.run(ct(14))
    assert rig.push.sent <= 16


@pytest.mark.parametrize("code", ["http_429", "http_507"])
async def test_a_refusal_backs_off_and_never_says_that_the_hub_is_gone(rig, code):
    await rig.run(ct(11))
    rig.push.sent, rig.push.refuse = 0, code
    await rig.run(ct(13))
    assert rig.told() == [] and rig.push.sent <= 6
    assert rig.dead.says == f"no off-site alarm: the push service refuses ({code})"
    rig.push.refuse = None
    await rig.run(ct(14, 30))
    assert ID in rig.push.held and rig.dead.says.startswith("off-site alarm on")
    assert rig.told() == []


async def test_nothing_can_be_taken_back_either_then_he_hears_that_all_is_well(rig):
    await rig.run(ct(11))
    rig.push.refuse, rig.push.refuse_cancel = "http_429", True
    await rig.run(ct(12))
    assert len(rig.told()) == 1  # cannot be avoided: the service rings and takes nothing any more
    rig.push.refuse, rig.push.refuse_cancel = None, False
    await rig.run(ct(14))
    assert len(rig.told()) == 2 and rig.told()[1].startswith("All clear")


async def test_the_days_own_limit_holds_and_leaves_no_gap(rig):
    await rig.run(ct(10, 1))
    assert A_DAY < 200  # well under the 250 of ntfy.sh, which the hub's other pushes share
    assert rig.dead.st is not None
    rig.dead.st.sent = MOVES_A_DAY - 3  # something used them up
    before = rig.push.sent
    await rig.run(ct(17, 55))  # midnight UTC is 18:00 here
    assert rig.push.sent - before == 4 and rig.told() == []
    assert rig.push.held[ID][0] == ct(18, 35)
    # it rings hours late: that is not "on", and scripts/heartbeat.sh goes by these words
    assert rig.dead.says.startswith("no off-site alarm for now") and "18:35" in rig.dead.says
    await rig.run(ct(22))
    assert rig.told() == [] and rig.push.held[ID][0] <= ct(22, 35)


async def test_first_start_with_the_push_service_down(rig):
    rig.push.down = True
    await rig.run(ct(12))
    assert rig.dead.says == "no off-site alarm: the push service has not confirmed it"
    rig.push.down = False
    await rig.run(ct(12, 20))
    assert ID in rig.push.held


# ---- planned work
async def test_a_planned_pause_is_silent_and_ends_by_itself(rig):
    await rig.run(ct(11))
    out = await rig.dead.pause(8, rig.now)
    assert out["held"] is True and "rings at 19:35" in out["note"]
    rig.up = False
    await rig.run(ct(19, 30))
    assert rig.told() == []
    await rig.run(ct(21))  # the hub never came back
    [(at, text)] = rig.push.phone
    assert at == ct(19, 35) and text == "The Agent Hub is not back. The planned pause ended 19:00."


async def test_the_hub_is_back_before_the_pause_ends(rig):
    await rig.run(ct(11))
    await rig.dead.pause(8, rig.now)
    rig.up = False
    await rig.run(ct(14))
    rig.up = True
    rig.start()
    rig.works = False  # still being worked on: no alarm for that either
    await rig.run(ct(18))
    rig.works = True
    before = rig.push.sent
    await rig.run(ct(18, 50))
    assert rig.push.sent == before
    await rig.run(ct(22))
    assert rig.told() == [] and rig.push.held[ID][0] <= ct(22, 35)
    rig.up = False
    await rig.run(ct(23))
    assert len(rig.told()) == 1  # on guard again


async def test_a_pause_ended_early_and_the_longest_one(rig):
    await rig.run(ct(11))
    await rig.dead.pause(24, rig.now)
    await rig.run(ct(11, 1))
    out = await rig.dead.pause(0, rig.now)
    assert out["held"] is True and rig.push.held[ID][0] == ct(11, 36)
    out = await rig.dead.pause(72, rig.now)
    assert out["held"] is True
    before = rig.push.sent
    await rig.run(ct(11, 40, day=13))
    assert rig.told() == [] and rig.push.sent - before <= 6


async def test_a_pause_says_so_when_the_push_service_does_not_have_it(rig):
    await rig.run(ct(11))
    rig.push.down = True
    out = await rig.dead.pause(8, rig.now)
    assert out["held"] is False and "may still ring" in out["note"]
    rig.push.down = False
    await rig.run(ct(11, 5))
    assert rig.push.held[ID][0] == ct(19, 35)


# ---- off
async def test_off_sends_nothing_says_so_and_takes_back_what_an_earlier_run_left(db):
    rig = Rig(db, ct(10))
    await rig.run(ct(11))
    rig.on = False
    rig.start()
    await rig.run(ct(13))
    assert rig.told() == [] and rig.push.held == {} and rig.dead.says == OFF
    before = rig.push.sent
    await rig.run(ct(15))
    assert rig.push.sent == before
    assert (await rig.dead.pause(1, rig.now))["note"] == OFF


async def test_without_an_ntfy_wake_it_says_so_plainly(rig, caplog):
    rig.push.channel = False
    with caplog.at_level("WARNING", logger="hub.deadman"):
        await rig.run(ct(11))
    assert rig.dead.says == NOWHERE and [r.message for r in caplog.records] == [NOWHERE]


# ---- a database that cannot be written, and the real client
async def test_with_the_database_stuck_the_message_rings_or_is_named_never_repeated(rig):
    """Another process holds the write lock, or the disk is full: its state cannot be noted, and it still says what is wrong."""
    import sqlite3

    await rig.run(ct(11))
    path = (await (await rig.db.conn.execute("PRAGMA database_list")).fetchone())[2]
    other = sqlite3.connect(path, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        rig.works = False
        sent = rig.push.sent
        await rig.run(ct(11, 40))
        assert len(rig.told()) == 1 and "doorbells" in rig.told()[0]
        assert rig.push.sent - sent == 1
    finally:
        other.rollback()
        other.close()
    rig.works = True
    await rig.run(ct(12))
    assert len(rig.told()) == 2


async def test_when_the_hub_cannot_even_read_his_topic_the_held_message_comes(rig, monkeypatch):
    """A write that never ends inside the hub: every read of the database gives up too (hub/db/conn.py ReadStalled)."""
    await rig.run(ct(11))
    rig.works = False

    async def stalled() -> bool:
        raise RuntimeError("a read waited 5 s")

    monkeypatch.setattr(rig.push, "ready", stalled)
    while rig.now < ct(13):
        rig.push.advance(rig.now)
        with pytest.raises(RuntimeError):
            await rig.dead.step(rig.now)
        rig.now += 5 * MIN
    assert len(rig.told()) == 1 and rig.told()[0].startswith("No sign of life")


async def test_over_his_own_ntfy_wake(db):
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={})

    wake = {"type": "ntfy", "target": {"url": "https://ntfy.example.com/hub-ayman"}}
    async with db.write() as c:
        await c.execute("UPDATE agents SET wake=? WHERE id='ayman'", (json.dumps(wake),))
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    watch = alive.Alive(clock=lambda: now.timestamp(), wall=lambda: now)
    now = ct(10)
    push = NtfyPush(db, POLICY, http=http, resolver=public_dns)
    dead = DeadMan(db, push, watch, on=True, tz=TZ)
    await dead.step(now)
    assert calls[0].url.path == f"/hub-ayman/{ID}" and calls[0].method == "POST"
    assert calls[0].headers["At"] == str(int(ct(10, 35).timestamp()))
    watch.parts.append(alive.Part("doorbells", 1, 0, now, ended=True))
    await dead.step(now + MIN)
    assert calls[1].url.path == calls[0].url.path and "At" not in calls[1].headers


@pytest.mark.parametrize("on", [True, False])
async def test_the_dispatcher_does_not_ring_for_its_lines_too(rig, monkeypatch, on):
    monkeypatch.setattr(attention, "ON", on)
    heard: list[str] = []

    class Tap:
        async def publish(self, room: str, seq: int, to: list[str]) -> None:
            heard.append(room)

    rig.dead.notifier = Tap()
    await rig.run(ct(11))
    rig.works = False
    await rig.run(ct(12))
    assert len(rig.told()) == 1 and len(heard) == int(on)
    if on:  # and what is heard of is decided already
        seq = (await rig.db.fetchone("SELECT MAX(seq) AS s FROM messages"))["s"]
        assert await attention.judge(rig.db, seq) is False


# ---- phase 5: a hub that keeps starting anew


async def _dies_every_minute(rig, times: int, flapping) -> None:
    for _ in range(times):
        rig.start()
        rig.dead.flapping = flapping
        await rig.dead.step(rig.now)
        rig.now += timedelta(seconds=60)
        rig.push.advance(rig.now)


async def test_a_hub_that_flaps_leaves_the_held_message_to_ring(rig):
    await rig.run(ct(11))  # all well: a message is held
    sent = rig.push.sent
    await _dies_every_minute(rig, 40, lambda: True)
    assert rig.push.sent == sent and len(rig.told()) == 1  # it rang by itself, and was never moved


async def test_the_same_deaths_without_the_guard_ring_nobody(rig):
    await rig.run(ct(11))
    await _dies_every_minute(rig, 40, lambda: False)
    assert rig.told() == []


async def test_a_flapping_hub_with_nothing_held_holds_one_message(rig):
    await _dies_every_minute(rig, 40, lambda: True)
    assert rig.push.sent == 1 and len(rig.told()) == 1
