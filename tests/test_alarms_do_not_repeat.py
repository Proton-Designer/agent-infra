"""Lesson from review (three times): a state that comes and goes must not be news every time.

Every function that puts a line before the owner is found by what it CALLS (the hub's two ways to his system DM, and `send_dm` on
the hosts), not by its name, and stands in one of two tables. When it may speak is decided by hub_teams/say_once.py:

  TABLE    decides from a state: gets 24 looks, 5 minutes apart. "bad, good, bad, good" says at most one thing; "stays bad" one
  EXEMPT   follows one event (a press, one ended sign-in), with why it cannot repeat itself

A new sender goes into one of them, and a second send inside a function that is listed changes its number in SENDS. An all-clear is
counted as well: it is a message too."""

from __future__ import annotations

import ast
import json
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import MethodType, SimpleNamespace
from typing import Any

import pytest

from hub_teams import signins

pytestmark = pytest.mark.guard

ROOT = Path(__file__).resolve().parents[1]
START = datetime(2026, 1, 1, 18, 0, tzinfo=UTC)  # noon in Texas: no quiet hours
LOOKS = 24
EVERY = timedelta(minutes=5)
FLAPS = [n % 2 == 1 for n in range(LOOKS)]  # bad, good, bad, good (True: good)
STAYS = [False] * LOOKS


# ---- the sign-in of a host: no database, so that `scripts/lesson_check.py` can run it on old commits ---------------------------
def claude_sign_in(states: Iterable[bool]) -> int:
    """How many messages the host sends about one account that was signed in, then reads as `states` (True: signed in)."""
    ends = START + timedelta(days=30)
    entry: dict = {}
    said = 0
    for n, fine in enumerate((True, *states)):
        status = signins.Status(fine, ends if fine else None)
        what, entry = signins.due(entry, status, START + n * EVERY)
        said += what is not None
    return said


def test_a_sign_in_that_comes_and_goes_says_at_most_one_thing():
    assert claude_sign_in(FLAPS) <= 1


def test_a_sign_in_that_stays_bad_says_exactly_one_thing():
    assert claude_sign_in(STAYS) == 1


# ---- the rest: each drive gives a look at the world as good or bad ------------------------------------------------------------
Look = Callable[[bool], Awaitable[None]]


class World:
    """A hub's database with the owner and one agent, a host's folder, and a clock the looks move."""

    def __init__(self, db: Any, folder: Path, patch: pytest.MonkeyPatch) -> None:
        self.db, self.folder, self.patch = db, folder, patch
        self.t, self.dms = START, 0
        self.hub = SimpleNamespace(notifier=None)

    def now(self) -> str:
        return self.t.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def epoch(self) -> float:
        return self.t.timestamp()

    def freeze(self, *modules: Any) -> None:
        world = self

        class Now(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return world.t.astimezone(tz)

        for m in modules:
            self.patch.setattr(m, "datetime", Now, raising=False)
            if hasattr(m, "now"):
                self.patch.setattr(m, "now", self.now)

    async def run(self, sql: str, *args: Any) -> None:
        async with self.db.write() as c:
            await c.execute(sql, args)

    def host(self, **more: Any) -> SimpleNamespace:
        """What a check of hub_teams/supervisor.py needs of its supervisor."""

        def send_dm(to: str, *_: Any) -> None:
            self.dms += to == "ayman"

        return SimpleNamespace(
            reg=SimpleNamespace(base=self.folder), host="box", api=SimpleNamespace(send_dm=send_dm), log=lambda *a, **k: None,
            clock=self.epoch, **more,
        )  # fmt: skip

    async def said(self) -> int:
        row = await self.db.fetchone(
            "SELECT COUNT(*) AS n FROM messages WHERE room_id='dm:ayman:system'"
        )
        return row["n"] + self.dms


async def overload(w: World) -> Look:
    from hub.machines import service

    async def may(*_: Any) -> bool:
        return True

    w.freeze(service)
    w.patch.setattr(service, "may_report", may)

    async def look(good: bool) -> None:
        await service.report(w.db, None, "box", {} if good else {"alert": "Load 90."}, None)  # type: ignore[arg-type]

    return look


async def queue_wait(w: World) -> Look:
    from hub.machines import service

    w.freeze(service)
    before: dict[str, Any] = {}

    async def look(good: bool) -> None:
        nonlocal before
        wait = {"who": "pal", "lane": "test", "waited_s": service.OWNER_AFTER_S, "why": ""}
        report: dict[str, Any] = {} if good else {"queue": wait}
        async with w.db.write() as c:
            await service._queue_wait(w.db, c, "box", report, before)
        before = report

    return look


def _always_on(w: World) -> Any:
    from hub.machines import service, vitals

    w.patch.setattr(service, "ALWAYS_ON", ("box",))
    w.patch.setattr(vitals, "_started", START - timedelta(days=1))
    return vitals


async def silent_machine(w: World) -> Look:
    vitals = _always_on(w)
    await w.run(
        "INSERT INTO machines(host, last_report_at, metrics) VALUES ('box',?,'{}')", w.now()
    )

    async def look(good: bool) -> None:
        if good:
            await w.run("UPDATE machines SET last_report_at=?", w.now())
        await vitals.sweep(w.db, w.hub, w.t)

    return look


async def service_down(w: World) -> Look:
    vitals = _always_on(w)

    async def look(good: bool) -> None:
        metrics = json.dumps({"services": {"down": [] if good else ["hub"]}})
        await w.run("INSERT OR REPLACE INTO machines(host, last_report_at, metrics) VALUES ('box',?,?)", w.now(), metrics)  # fmt: skip
        await vitals.sweep_services(w.db, w.hub, w.t)

    return look


async def brain_outage(w: World) -> Look:
    """The indexer's own alarms and the hub's notice together."""
    from brain.alerts import Alerts
    from hub.delivery import brain_notices

    w.freeze(brain_notices)
    w.patch.setattr(brain_notices, "_the_indexer", lambda *_: None)
    request: Any = SimpleNamespace(app=SimpleNamespace(state=w.hub))

    class Sink:
        async def notice(self, kind: Any, numbers: dict[str, float], ids: list[str]) -> bool:
            notice = brain_notices.Notice(kind=kind, value=numbers["value"], ids=ids)
            await brain_notices.brain_notice(notice, request, None, w.db)  # type: ignore[arg-type]
            return True

    alerts = Alerts(Sink(), clock=w.epoch)

    async def look(good: bool) -> None:
        await (alerts.recovered() if good else alerts.auth_expired())
        await brain_notices.sweep(w.db, w.hub, w.t)

    return look


async def jumped_clock(w: World) -> Look:
    from hub import clockguard

    off = 0.0
    guard = clockguard.Guard(w.db, wall=lambda: w.epoch() + off, mono=w.epoch, boot="one")
    await guard.holds()

    async def look(good: bool) -> None:
        nonlocal off
        off = 0.0 if good else 40 * 86400.0
        await guard.holds()

    return look


async def old_token(w: World) -> Look:
    from hub.auth.rotation import check_rotation
    from hub.auth.tokens import issue_token

    async with w.db.write() as c:
        await issue_token(c, "pal", None)

    async def look(good: bool) -> None:
        made = (w.t - timedelta(days=1 if good else 200)).isoformat()
        await w.run("UPDATE tokens SET created_at=?", made)
        await check_rotation(w.db, None, 90, lambda: w.t)

    return look


async def failed_check(w: World) -> Look:
    from hub.gates import service

    async def enforce(*_: Any) -> str:
        return "enforce"

    w.patch.setattr(service, "ON", True)
    w.patch.setattr(service, "mode_of", enforce)

    async def look(good: bool) -> None:
        if not good:
            await service.check(w.db, None, "proof_done", "pal", "no proof", task_id="T1", at=w.t)

    return look


async def admission(w: World) -> Look:
    from hub.gates import admissions, service

    w.freeze(admissions, service)
    w.patch.setattr(service, "ON", True)
    label = next(iter(admissions.PATTERNS))

    async def look(good: bool) -> None:
        if not good:
            await admissions.check(w.db, None, "pal", [label], task_id="T1")

    return look


async def unread(w: World) -> Look:
    """He writes to an agent; it reads that five minutes later, or never."""
    from hub.delivery import unread as part

    cfg = part.Config(after_s=900, alarm="on", reach="off", reach_at="")
    n = 0
    await w.run("INSERT INTO rooms(id, kind, created_at) VALUES ('dm-x','dm',?)", w.now())
    for who in ("ayman", "pal"):
        await w.run("INSERT INTO members(room_id, agent_id, joined_at) VALUES ('dm-x',?,?)", who, w.now())  # fmt: skip

    async def look(good: bool) -> None:
        nonlocal n
        n += 1
        if good:
            await w.run("UPDATE members SET last_read_seq=(SELECT MAX(seq) FROM messages WHERE room_id='dm-x') WHERE agent_id='pal'")  # fmt: skip
        else:
            await w.run("INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,'dm-x','ayman','text','hi','[]',?)", f"m{n}", w.now())  # fmt: skip
        await part.sweep(w.db, None, cfg, w.t)

    return look


async def doorbell(w: World) -> Look:
    from hub.delivery.wake import WakeDispatcher

    bell: Any = SimpleNamespace(_now=w.epoch, _clock=lambda: w.t, db=w.db, notifier=None)  # fmt: skip

    async def look(good: bool) -> None:
        if not good:
            await WakeDispatcher._owner_alert(bell, "Doorbell failed.", "doorbell_failed", ("pal", "http_500"))  # fmt: skip

    return look


async def relaunch(w: World) -> Look:
    from hub.teams import identity

    w.freeze(identity)
    await w.run("INSERT INTO teams(id, name, host, created_at, updated_at) VALUES ('crew','Crew','box',?,?)", w.now(), w.now())  # fmt: skip
    await w.run("INSERT INTO team_member_state(team_id, agent_id, state, reported_at) VALUES ('crew','pal','up',?)", w.now())  # fmt: skip

    async def look(good: bool) -> None:
        if not good:
            team = {"id": "crew", "name": "Crew", "room_id": None}
            await identity.note_relaunch(w.db, None, team, "pal")

    return look


async def deaf_collector(w: World) -> Look:
    """The line goes out through the one sender's outbox: what it puts there is counted."""
    from hub.items import store
    from hub.items.sender import Sender

    async def put(*_: Any) -> None:
        w.dms += 1

    sender: Any = SimpleNamespace(_up_since=START, put=put)
    async with w.db.write() as c:
        await store.collector_on(c, "mail", START)

    async def look(good: bool) -> None:
        async with w.db.write() as c:
            if good:
                await store.collector_ok(c, "mail", w.t)
            await Sender._alarms(sender, c, w.t)

    return look


async def disk(w: World) -> Look:
    from hub_teams import supervisor as s

    host: Any = w.host()

    async def look(good: bool) -> None:
        free = s.DISK_CLEAR if good else s.DISK_LOW - 1
        s.TeamSupervisor.check_disk(host, w.epoch(), lambda: free, lambda: "x")

    return look


async def scratch(w: World) -> Look:
    from hub_teams import supervisor as s

    host: Any = w.host()
    over = w.folder / "scratch_over.json"

    async def look(good: bool) -> None:
        if good:
            over.unlink(missing_ok=True)
        else:
            over.write_text(json.dumps({"over": {"/a/b/c": {"bytes": 9, "cap": 1}}}))
        s.TeamSupervisor.check_scratch(host, w.epoch())

    return look


async def tailnet_key(w: World) -> Look:
    from hub_teams import supervisor as s

    host: Any = w.host(_tailkey_seen=None)

    ends = START + timedelta(days=1)

    async def look(
        good: bool,
    ) -> None:  # good: its date cannot be read for a while, as when the program restarts
        s.TeamSupervisor.check_tailnet_key(host, w.epoch(), lambda: None if good else ends)

    return look


LEAD: Any = SimpleNamespace(agent_id="pal", role_title="Lead", window="w")
CREW: Any = SimpleNamespace(lead=LEAD, slug="crew", tmux_session="t")


async def crash_loop(w: World) -> Look:
    from hub_teams import supervisor as s

    host: Any = w.host()
    memory: dict[str, Any] = {}

    async def look(good: bool) -> None:
        if not good:
            s.TeamSupervisor._crashloop_alert(host, CREW, LEAD, memory, w.epoch(), 5)

    return look


async def lost_identity(w: World) -> Look:
    from hub_teams import supervisor as s

    host: Any = w.host()
    host._since = {}
    host._for = MethodType(s.TeamSupervisor._for, host)
    memory: dict[str, Any] = {}

    async def look(good: bool) -> None:
        s.TeamSupervisor.check_lost(host, CREW, LEAD, memory, not good, w.epoch())

    return look


def at_dialogs(w: World) -> tuple[Any, Any, dict[str, Any]]:
    """A host that looks at the lead's window, its team and the team's memory."""
    from hub_teams import supervisor as s

    host: Any = w.host(_since={}, _dialog_mark={}, resubmit=lambda *_: None, _login_live=lambda *_: None)  # fmt: skip
    host._session_since = lambda *_: ("", 0.0)
    for name in ("_for", "_this_dialog"):
        setattr(host, name, MethodType(getattr(s.TeamSupervisor, name), host))
    host.t = SimpleNamespace(has_session=lambda _: True, windows=lambda _: ["w"])
    memory: dict[str, Any] = {}
    host.reg.memory, host.reg.save_memory = lambda _: memory, lambda *_: None
    w.patch.setattr(s.identity, "limit_stop", lambda *_: "")
    return host, SimpleNamespace(**vars(CREW), members=[LEAD]), memory


async def dialog(w: World) -> Look:
    """A lead's window at a dialog. The host looks every few seconds: here at the start and the end of each five minutes."""
    from hub_teams import supervisor as s

    host, crew, _ = at_dialogs(w)
    w.patch.setattr(s.dialogs, "blocked_screen", lambda _: ("", ""))
    w.patch.setattr(s.dialogs, "showing_dialog", bool)
    w.patch.setattr(s.dialogs, "dialog_kind", lambda _: ("permission", "Bash"))

    async def look(good: bool) -> None:
        host._pane = lambda *_: "" if good else "a dialog"
        for later in (0.0, s.DIALOG_ALERT_S + 60):
            s.TeamSupervisor.check_dialogs(host, crew, w.epoch() + later)

    return look


# the function that calls a sender -> the drives of what decides there
TABLE: dict[str, tuple[Callable[[World], Awaitable[Look]], ...]] = {
    "hub/auth/rotation.py:check_rotation": (old_token,),
    "hub/clockguard.py:_tell": (jumped_clock,),
    "hub/delivery/unread.py:_alert": (unread,),
    "hub/delivery/brain_notices.py:brain_notice": (brain_outage,),
    "hub/delivery/wake.py:_owner_alert": (doorbell,),
    "hub/gates/admissions.py:check": (admission,),
    "hub/gates/service.py:check": (failed_check,),
    "hub/items/sender.py:_line": (deaf_collector,),
    "hub/machines/service.py:_queue_wait": (queue_wait,),
    "hub/machines/service.py:_tell_owner": (overload,),
    "hub/machines/vitals.py:_tell": (silent_machine, service_down),
    "hub/teams/identity.py:note_relaunch": (relaunch,),
    "hub_teams/supervisor.py:_crashloop_alert": (crash_loop,),
    "hub_teams/supervisor.py:check_dialogs": (dialog,),
    "hub_teams/supervisor.py:check_disk": (disk,),
    "hub_teams/supervisor.py:check_lost": (lost_identity,),
    "hub_teams/supervisor.py:check_scratch": (scratch,),
    "hub_teams/supervisor.py:check_tailnet_key": (tailnet_key,),
}
EXEMPT = {
    "hub/agents/owner_view_lost.py:noted": "one approval of an app",
    "hub/agents/service.py:revoke": "one revocation: the agent is gone after it",
    "hub/board.py:_say": "the answer to what he just wrote",
    "hub/bridges/slack_bridge.py:_note_identity": "who posts as him changed: he is to hear of each change",
    "hub/delivery/brain_notices.py:sweep": "the all-clear of brain_notice, driven there",
    "hub/delivery/deadman.py:_line": "what already rang on his phone, or its all-clear",
    "hub/delivery/digest.py:post_daily": "a clock slot, once a day",
    "hub/delivery/unread.py:silent": "once per message shown; forgotten only at a sign of life (tests/delivery/test_unread_silent.py)",
    "hub/delivery/unread.py:_all_clear": "the all-clear of _alert, driven there",
    "hub/delivery/wake.py:_tell_lapse": "through _owner_alert, driven there",
    "hub/delivery/wake.py:_email_wake": "through _owner_alert, driven there",
    "hub/delivery/wake.py:_github_wake": "through _owner_alert, driven there",
    "hub/delivery/wake.py:_send": "through _owner_alert, driven there",
    "hub/delivery/wake.py:_webhook_wake": "through _owner_alert, driven there",
    "hub/delivery/wake.py:_codex_refused": "follows one wake, and not within an hour of the last",
    "hub/items/sender.py:_rang_by_itself": "what the push service delivered, each once",
    "hub/messages/attention.py:collect": "one line per dated line of a log or order",
    "hub/messages/system_posts.py:notify_owner": "the way itself",
    "hub/oauth/families.py:_ran_out_long_ago": "one list of sign-ins that it closes",
    "hub/oauth/families.py:_warn": "once per sign-in, remembered in the audit log",
    "hub/oauth/families.py:connection_ended": "one sign-in ended, which cannot come back",
    "hub/oauth/server.py:oauth_routes.auto_approve": "one approval of an app",
    "hub/oauth/service.py:post_owner_line": "one approval of an app",
    "hub/console/blocker_pass.py:_escalate": "one wait on one card: once if Haiku never read it, once after the try or when nobody could try; to Ayman only without a lead",
    "hub/scratch/follow.py:_tell": "once per wait, and once per card and state; written to hub_state before it is said",
    "hub/teams/ask_owner.py:create": "one question, with a limit per hour",
    "hub/teams/delivery.py:_ping": "one version of one directive, remembered on its row",
    "hub/teams/pipeline.py:notify_blocker": "one blocker that an agent put on one card",
    "hub/teams/pipeline.py:_owner_line": "one step of one card",
    "hub_teams/provision.py:_kickoff": "a new team's first order, to its lead",
    "hub_teams/signin_watch.py:_tell": "once per restart of an agent, remembered in its ledger",
    "hub_teams/supervisor.py:_lost_socket": "to the team's lead",
    "hub_teams/supervisor.py:_remember_failed": "once per failed prompt",
    "hub_teams/supervisor.py:_renew_look": "to the team's lead, once per member that did not come back (its team is then off the list)",
    "hub_teams/supervisor.py:_say_if_damaged": "to the team's lead",
    "hub_teams/supervisor.py:_say_if_held": "to the team's lead",
    "hub_teams/supervisor.py:_wake_failed": "the second failed start in a row, once",
    "hub_teams/supervisor.py:apply_edit": "to the agent that was edited",
    "hub_teams/supervisor.py:check_build_room": "to the leads, once a day (tests/scripts/test_disk_sweep.py)",
    "hub_teams/supervisor.py:check_record": "to the team's lead",
    "hub_teams/supervisor.py:check_signins.send": "hub_teams/signins.py:due, driven above",
    "hub_teams/supervisor.py:check_memory.send": "hub_teams/history.py:warn: once a day per line (tests/hub_teams/test_history.py)",
    "hub_teams/supervisor.py:check_small_ones": "to a team's lead, once for each set of small changes",
}
# how often each of them sends, where it is not once: the calls in it, and for a helper (`_tell`) the calls of it in its own file
SENDS: dict[str, int] = {
    "hub/delivery/deadman.py:_line": 3,
    "hub/delivery/unread.py:_alert": 3,
    "hub/delivery/wake.py:_email_wake": 2,
    "hub/delivery/wake.py:_tell_lapse": 2,
    "hub/delivery/wake.py:_webhook_wake": 2,
    "hub/items/sender.py:_line": 2,
    "hub/machines/vitals.py:_tell": 4,
    "hub/oauth/families.py:connection_ended": 2,
    "hub/console/blocker_pass.py:_escalate": 3,
    "hub/scratch/follow.py:_tell": 2,
    "hub_teams/signin_watch.py:_tell": 2,
    "hub_teams/supervisor.py:_wake_failed": 2,
}
# the two ways to his system DM, and the helpers that other functions and files send through
HUB_WAYS = {"notify_owner", "dispatch_owner", "_owner_line", "post_owner_line", "_owner_alert"}
HOST_WAYS = {"send_dm"}


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from hub.db import migrate
    from hub.db.conn import Database

    db = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(db)
    await migrate.seed(db)
    w = World(db, tmp_path, monkeypatch)
    for who, kind, tier in (("ayman", "human", "owner"), ("pal", "claude_code", "local")):
        await w.run("INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES (?,?,'permanent',?,'2025-01-01T00:00:00.000Z')", who, kind, tier)  # fmt: skip
    yield w
    await db.close()


async def messages(w: World, drive: Callable[[World], Awaitable[Look]], states: list[bool]) -> int:
    look = await drive(w)
    for good in states:
        w.t += EVERY
        await look(good)
    return await w.said()


DRIVES = [d for drives in TABLE.values() for d in drives]


@pytest.mark.parametrize("drive", DRIVES, ids=lambda d: d.__name__)
async def test_comes_and_goes_says_at_most_one_thing(world: World, drive):
    assert await messages(world, drive, FLAPS) <= 1


@pytest.mark.parametrize("drive", DRIVES, ids=lambda d: d.__name__)
async def test_stays_bad_says_exactly_one_thing(world: World, drive):
    assert await messages(world, drive, STAYS) == 1


# ---- and the other side: what is new must not wait ------------------------------------------------------------------------------
CLEARS = [
    brain_outage,
    service_down,
    silent_machine,
]  # these say that it is over; the unread alarm decides by itself
SAY_ONCE = [brain_outage, crash_loop, dialog, disk, doorbell, overload, queue_wait, relaunch, scratch, service_down, silent_machine]  # fmt: skip


@pytest.mark.parametrize("drive", SAY_ONCE, ids=lambda d: d.__name__)
async def test_an_outage_not_told_in_the_last_six_hours_is_told_at_the_first_look(world: World, drive):  # fmt: skip
    look = await drive(world)
    slow = (service_down, silent_machine)  # these wait for five minutes of evidence, as before
    for _ in range(2):
        before = await world.said()
        for _ in range(3 if drive in slow else 1):
            world.t += EVERY
            await look(False)
        assert await world.said() == before + 1
        for _ in range(8):  # good for 40 minutes
            world.t += EVERY
            await look(True)
        world.t += timedelta(hours=6)
        await look(True)


@pytest.mark.parametrize("drive", SAY_ONCE, ids=lambda d: d.__name__)
async def test_what_came_back_within_six_hours_and_stays_is_told_when_they_are_over(world: World, drive):  # fmt: skip
    """Quiet is not forgotten: the second outage begins half an hour after the first and does not end."""
    look = await drive(world)
    for good in [False] * 3 + [True] * 2 + [False] * 64:
        world.t += EVERY
        await look(good)
    assert await world.said() == 1
    for _ in range(14):  # the indexer reports once an hour
        world.t += EVERY
        await look(False)
    assert await world.said() == 2


@pytest.mark.parametrize("drive", CLEARS, ids=lambda d: d.__name__)
async def test_an_all_clear_waits_fifteen_minutes_and_what_breaks_after_it_is_told_at_once(world: World, drive):  # fmt: skip
    look = await drive(world)
    said = []
    for good in ([False] * 4 + [True] * 2 + [False] * 4 + [True] * 6) * 3:  # 4 hours
        world.t += EVERY
        await look(good)
        said.append(await world.said())
    # good from look 10 to 15: the all-clear at 13. Bad again at 16, told at the first look that the alarm takes for bad; then quiet,
    # because there was no second all-clear
    first = {brain_outage: 16, silent_machine: 17, service_down: 18}[drive]
    assert said[12] == 1 and said[13] == said[first - 1] == 2 and said[first] == said[-1] == 3


@pytest.mark.parametrize("drive", [d for d in SAY_ONCE if d not in CLEARS], ids=lambda d: d.__name__)  # fmt: skip
async def test_without_an_all_clear_the_six_hours_hold_however_long_it_was_good(world: World, drive):  # fmt: skip
    look = await drive(world)
    for good in [False] + [True] * 12 + [False] * 4 + [True] * 12 + [False]:
        world.t += EVERY
        await look(good)
    assert await world.said() == 1


@pytest.mark.parametrize("drive", [*CLEARS, overload, queue_wait], ids=lambda d: d.__name__)
async def test_what_is_on_when_the_records_begin_is_not_repeated_and_keeps_its_all_clear(world: World, drive):  # fmt: skip
    """The deploy: a hub without records told it; then also what a lost record would do."""
    look = await drive(world)
    for _ in range(3):
        world.t += EVERY
        await look(False)
    assert await world.said() == 1
    await world.run("DELETE FROM hub_state WHERE key LIKE 'told:%'")
    for good in [False] * 3 + [True] * 6:
        world.t += EVERY
        await look(good)
    assert await world.said() == (2 if drive in CLEARS else 1)


@pytest.mark.parametrize("drive", CLEARS, ids=lambda d: d.__name__)
async def test_an_all_clear_goes_out_also_when_it_ends_at_the_very_deploy(world: World, drive):
    look = await drive(world)
    for _ in range(3):
        world.t += EVERY
        await look(False)
    await world.run("DELETE FROM hub_state WHERE key LIKE 'told:%'")
    for _ in range(6):
        world.t += EVERY
        await look(True)
    assert await world.said() == 2


async def test_a_short_stop_of_a_service_starts_the_fifteen_minutes_again(world: World):
    look = await service_down(world)
    said = []
    for good in [False] * 3 + [True] * 2 + [False] + [True] * 5:
        world.t += EVERY
        await look(good)
        said.append(await world.said())
    assert said[7] == 1 and said[-1] == 2  # without the stop it would have been said at look 6


async def test_another_machine_agent_or_scratchpad_and_a_fuller_disk_do_not_wait(world: World):
    from hub.delivery.wake import WakeDispatcher
    from hub.machines import service
    from hub.teams import identity
    from hub_teams import supervisor as s

    bell: Any = SimpleNamespace(_clock=lambda: world.t, db=world.db, notifier=None)
    host: Any = world.host()
    team = {"id": "crew", "name": "Crew", "room_id": None}
    memory: dict[str, Any] = {}
    (world.folder / "scratch_over.json").write_text("{}")
    await overload(world)
    world.freeze(identity)

    async def scratchpads(n: int) -> None:
        over = {f"/a/{k}/c": {"bytes": 9, "cap": 1} for k in range(n + 1)}
        (world.folder / "scratch_over.json").write_text(json.dumps({"over": over}))
        s.TeamSupervisor.check_scratch(host, world.epoch())

    async def crash(n: int) -> None:
        who: Any = SimpleNamespace(agent_id=f"a{n}", role_title="x", window="w")
        crew: Any = SimpleNamespace(lead=who, slug="crew", tmux_session="t")
        s.TeamSupervisor._crashloop_alert(host, crew, who, memory, world.epoch(), 5)

    async def fuller(n: int) -> None:
        s.TeamSupervisor.check_disk(host, world.epoch(), lambda: (8 - 5 * n) * 2**30, lambda: "x")

    for again in (
        lambda n: service.report(world.db, None, f"box{n}", {"alert": "Load 90."}, None),  # type: ignore[arg-type]
        lambda n: WakeDispatcher._owner_alert(bell, "x", "doorbell_failed", (f"a{n}", "http_500")),
        lambda n: WakeDispatcher._owner_alert(bell, "x", "doorbell_failed", ("a0", f"http_{n}")),
        lambda n: identity.note_relaunch(world.db, None, team, f"a{n}"),
        scratchpads,
        crash,
        fuller,
    ):
        before = await world.said()
        for n in (0, 1, 1):
            await again(n)
        assert await world.said() == before + 2


async def test_a_crash_loop_says_how_often_it_happened_in_the_meantime(world: World):
    from hub_teams import supervisor as s

    lines: list[str] = []
    host: Any = world.host()
    host.api.send_dm = lambda _to, text, _data: lines.append(text)
    memory: dict[str, Any] = {}
    for k in range(8):
        s.TeamSupervisor._crashloop_alert(host, CREW, LEAD, memory, world.epoch() + k * 3600, 5)
        memory = json.loads(json.dumps(memory))  # as it is kept on disk
    since = s.say_once.local(world.epoch() + 3600)
    assert len(lines) == 2 and lines[1].endswith(f" It happened 6 times since {since}.")


async def test_another_question_of_a_lead_is_told_and_the_same_one_is_not(world: World):
    from hub_teams import supervisor as s
    from tests.hub_teams.test_dialog_kind import INPUT_BOX, PERMISSION_BASH, QUESTION

    host, crew, memory = at_dialogs(world)
    other = QUESTION.replace("the graph rebuild drill", "the restore drill")

    async def minutes(n: int, pane: Callable[[int], str]) -> int:
        """How many messages came while the window showed this for n minutes (two looks a minute)."""
        before = world.dms
        for k in range(2 * n):
            world.t += timedelta(seconds=30)
            host._pane = lambda *_, k=k: pane(k)
            s.TeamSupervisor.check_dialogs(host, crew, world.epoch())
        return world.dms - before

    assert await minutes(4, lambda _: QUESTION) == 1
    assert await minutes(1, lambda _: INPUT_BOX) == 0
    assert await minutes(4, lambda _: QUESTION) == 0  # the same one, back again
    assert await minutes(1, lambda _: other) == 0  # its own two minutes, also with no pause between
    assert await minutes(3, lambda _: other) == 1
    assert await minutes(1, lambda _: INPUT_BOX) == 0
    assert await minutes(3, lambda _: PERMISSION_BASH) == 1  # another kind
    assert await minutes(4, lambda k: QUESTION if k % 2 else INPUT_BOX) == 0
    assert await minutes(6 * 60, lambda _: INPUT_BOX) == 0
    assert await minutes(3, lambda _: QUESTION) == 1  # hours later
    assert len(memory["dialog_alert"]["pal"]) == 1 and "drill" not in json.dumps(memory)
    await minutes(7 * 60, lambda _: INPUT_BOX)
    moving = lambda k: QUESTION.replace("Tonight", f"In {k} seconds")  # noqa: E731
    assert await minutes(60, moving) == 1  # a text that never stands still: once, by its kind


def senders(root: Path, tops: tuple[str, ...], ways: set[str]) -> dict[str, int]:
    """Every function that sends -> how often (see SENDS)."""
    found: Counter[str] = Counter()
    for path in (p for top in tops for p in (root / top).rglob("*.py")):
        text = path.read_text()
        if not any(w in text for w in ways):
            continue
        calls: list[tuple[str, str]] = []  # (the function it stands in, what it calls)

        def walk(node: ast.AST, inside: str, calls: list[tuple[str, str]] = calls) -> None:
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                inside = f"{inside}.{node.name}" if inside else node.name
            if isinstance(node, ast.Call):
                calls.append((inside, getattr(node.func, "attr", getattr(node.func, "id", ""))))
            for child in ast.iter_child_nodes(node):
                walk(child, inside)

        walk(ast.parse(text), "")
        here = Counter(inside for inside, called in calls if called in ways)
        for name, n in here.items():
            helper = name.startswith("_") and "." not in name and name not in ways
            used = sum(called == name for _, called in calls) if helper else 0
            found[f"{path.relative_to(root).as_posix()}:{name}"] = n - 1 + max(1, used)
    return found


def all_senders(root: Path) -> dict[str, int]:
    return senders(root, ("hub",), HUB_WAYS) | senders(root, ("hub_teams", "hub_node"), HOST_WAYS)


def test_every_sender_is_in_one_of_the_tables():
    found = all_senders(ROOT)
    known = [*TABLE, *EXEMPT]
    assert set(found) - set(known) == set(), "say what it does when its state comes and goes"
    assert set(known) - set(found) == set(), "gone: take it out of its table"
    assert len(known) == len(set(known))
    assert {k: n for k, n in found.items() if n != 1} == SENDS, (
        "it sends at another place too: is that driven?"
    )


@pytest.mark.parametrize(
    "planted, where, n",
    [
        ("async def news(db):\n    await pipeline._owner_line(db, None, 'x', 'y')\n", "news", 1),
        ("async def news(db):\n    await service.post_owner_line(db, 'x', 'y')\n", "news", 1),
        ("async def news(db):\n    await notify_owner(db)\n    if db:\n        await notify_owner(db)\n", "news", 2),
        ("async def _tell(db):\n    await notify_owner(db)\nasync def a(db):\n    await _tell(db)\nasync def b(db):\n    await _tell(db)\n", "_tell", 2),
    ],
    ids=["through the cards' line", "through the sign-ins' line", "a second send", "a second use of a helper"],
)  # fmt: skip
def test_a_planted_sender_is_found(tmp_path: Path, planted: str, where: str, n: int):
    (tmp_path / "hub").mkdir()
    (tmp_path / "hub" / "new.py").write_text(planted)
    assert all_senders(tmp_path) == {f"hub/new.py:{where}": n}
