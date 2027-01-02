"""Is the hub at work (hub/alive.py): every background loop says so after a pass that ended well, and /readyz names the one that
does not. The hub here is the real one, with every part switched on and its clocks turned fast."""

from __future__ import annotations

import ast
import asyncio
import gc
import importlib
import socket
import sqlite3
import weakref
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from hub import alive
from hub.app import create_app
from hub.config import Settings
from hub.delivery import deadman

HUB = Path(__file__).resolve().parents[1] / "hub"
SLEEP = asyncio.sleep
# tasks that are no loops of the hub: each belongs to one request, one connection or one piece of work, or is watched another way
OTHER_TASKS = {
    "alive.py": 2,  # `start` itself
    "app.py": 1,  # one #ops line for a loop that returned: one write, then it ends
    "teams/provision.py": 1,  # one provisioning run; hub/teams/provision.py sweep_silent watches it
    "public/server.py": 1,  # followed in hub/app.py ("public endpoint")
    "delivery/stream.py": 2,  # one open stream
    "bridges/start.py": 1,  # only waits for the bridges, which are watched
    "mcp/hub.py": 2,  # the session managers of a tool set, entered before the hub serves
    "console/brain_graph.py": 1,  # runs while a page is open
    "console/blocker_pass.py": 1,  # one pass, then it ends; the teams sweep that starts it is watched
    "sorter/session.py": 3,  # one sorter session and its two pipes, awaited or killed before `sort` returns
}
# what each loop does in one pass: broken, it must fall silent
PASSES = [
    ("memory of the macOS file-event service", "hub.machine_memory", "check"),
    ("keeper", "hub.keeper_beat", "turn"),
    ("doorbells", "hub.delivery.wake", "WakeDispatcher.tick"),
    ("doorbells", "hub.delivery.wake", "WakeDispatcher._check_lapses"),  # steps the tick catches
    ("doorbells", "hub.delivery.wake", "WakeDispatcher._release_held"),
    ("doorbells", "hub.delivery.wake", "WakeDispatcher._ring_unrung"),
    ("clean-up of ended sessions", "hub.delivery.reaper", "reap_once"),
    ("team sweep", "hub.teams.sweep", "pipeline.sweep_notifications"),
    ("team sweep", "hub.machines.vitals", "sweep"),  # steps the sweep catches
    ("team sweep", "hub.machines.vitals", "gap"),
    ("rules", "hub.rules.tick", "once"),
    ("questions to you", "hub.teams.ask_owner", "sweep"),
    ("chat clean-up", "hub.console.retention", "run"),
    ("token age check", "hub.auth.rotation", "check_rotation"),
    ("librarian trigger", "hub.delivery.librarian", "check_librarian"),
    ("daily digest", "hub.delivery.digest", "post_daily"),
    ("repeat of unread messages", "hub.delivery.ladder", "sweep"),
    ("unread alarm", "hub.delivery.unread", "sweep"),
    ("unread alarm", "hub.delivery.unread", "reach"),
    ("usage limits", "hub.delivery.quota", "release"),
    ("messages to roles", "hub.messages.roles", "sweep"),
    ("loop breaks", "hub.messages.breaks", "ring_due"),
    ("alerts to you", "hub.messages.attention", "collect"),
    ("dismissed notices", "hub.console.home", "forget_recovered"),
    ("board against git", "hub.teams.truth", "sweep"),
    ("scope of changes", "hub.teams.scope", "sweep"),
    ("check for outside text", "hub.trust.service", "sweep"),
    ("facts", "hub.facts.watch", "sweep"),
    ("reminders", "hub.items.sender", "Sender.tick"),
    ("your answers and owners", "hub.board", "Board.replies"),
    ("your answers and owners", "hub.board", "Board.owners_turn"),
    ("your answers and owners", "hub.board", "Board.clean"),
    ("sorting", "hub.sorter.service", "Sorting.turn"),
    ("scratch pad", "hub.scratch.service", "Pad.turn"),
    ("AI news", "hub.news.service", "News.turn"),
    ("off-site alarm", "hub.delivery.deadman", "DeadMan.step"),
    ("connector sign-ins", "hub.oauth.families", "sweep"),
    ("what repeats", "hub.machines.incidents", "look"),
    ("database upkeep", "hub.db.upkeep", "settle"),
    ("message probe", "hub.machines.message_probe", "once"),
]


@asynccontextmanager
async def running(tmp_path, monkeypatch) -> AsyncIterator[httpx.AsyncClient]:
    async def fast(delay: float, *args) -> None:
        await SLEEP(min(delay, 0.05))

    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        db_path=str(tmp_path / "hub.db"),
        digest_at="00:00",
        wake_ladder=True,
        attention=True,
        quota_aware=True,
        pipeline_truth=True,
        public_enabled=False,
        public_oauth_enabled=True,
        heartbeat_alerts=str(tmp_path / "alerts"),
        facts="on",
        owners="on",
        items_sender="on",
    )
    app = create_app(settings)
    monkeypatch.setattr(asyncio, "sleep", fast)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    monkeypatch.setattr(asyncio, "sleep", SLEEP)


async def heard(c: httpx.AsyncClient, but: set[str], seconds: float = 20) -> set[str]:
    """Waits until nothing but `but` is unheard; what is still unheard then."""
    for _ in range(int(seconds / 0.1)):
        missing = set((await c.get("/readyz")).json()["not_heard_yet"])
        if missing <= but:
            break
        await SLEEP(0.1)
    return missing


@pytest.mark.guard
async def test_every_loop_of_the_hub_reports_a_good_pass(tmp_path, monkeypatch):
    async with running(tmp_path, monkeypatch) as c:
        names = [p.name for p in c._transport.app.state.alive.parts]  # type: ignore[attr-defined]
        ours = {"database writes", "free disk space (under 2 GB)"}  # their own tests are below
        assert len(names) == len(set(names)) and {n for n, _, _ in PASSES} | ours == set(names)
        parts = c._transport.app.state.alive.parts  # type: ignore[attr-defined]
        no_restart = {p.name: p.repair for p in parts if p.repair != "restart"}
        assert (
            no_restart
            == {
                "free disk space (under 2 GB)": "disk",
                "keeper": "none",
                "memory of the macOS file-event service": "none",
                "database upkeep": "none",
                "message probe": "none",  # a message that does not arrive is the finding, a restart is not its cure
            }
        )
        assert await heard(c, set()) == set()
        got = await c.get("/readyz")
        assert got.status_code == 200 and got.json()["status"] == "ready"


@pytest.mark.parametrize("name,module,what", PASSES, ids=[f"{n}: {w}" for n, _, w in PASSES])
async def test_a_loop_whose_pass_fails_falls_silent(tmp_path, monkeypatch, name, module, what):
    """Each of them catches its own errors and carries on, which used to look exactly like working."""

    calls = 0

    async def broken(*args, **kw):
        nonlocal calls
        calls += 1
        raise RuntimeError("broken")

    owner = importlib.import_module(module)
    *way, attr = what.split(".")
    for step in way:
        owner = getattr(owner, step)
    monkeypatch.setattr(owner, attr, broken)
    async with running(tmp_path, monkeypatch) as c:
        assert await heard(c, {name}) <= {name}
        for _ in range(
            100
        ):  # it has had its turn, and another: a beat after the first would show by now
            if calls >= 2:
                break
            await SLEEP(0.05)
        assert calls >= 2 and await heard(c, {name}) == {name}
        state = c._transport.app.state.alive  # type: ignore[attr-defined]
        [part] = [p for p in state.parts if p.name == name]
        part.since -= part.limit_s + 1  # its time is over
        got = await c.get("/readyz")
        assert got.status_code == 503 and [p["part"] for p in got.json()["late"]] == [name]
        assert (await c.get("/healthz")).status_code == 200


@pytest.mark.parametrize("which", ["doorbells", "a bridge"])
async def test_a_doorbell_that_can_decide_nothing_falls_silent_and_one_bad_message_does_not_stop_it(tmp_path, which):  # fmt: skip
    """The error of one message is caught, so that the next is still rung. When every message fails, nobody is rung any more."""
    from hub.bridges.doorbell import DoorbellCore
    from hub.db.conn import Database
    from hub.db.migrate import migrate, seed
    from hub.delivery.notify import Notifier
    from hub.delivery.wake import WakeDispatcher, WakePolicy

    db = await Database.open(str(tmp_path / "hub.db"))
    await migrate(db)
    await seed(db)
    hub, notifier, broken = alive.open_hub(), Notifier(), {1, 3, 4, 5}
    seen: list[int] = []

    async def on_message(seq: int) -> None:
        seen.append(seq)
        if seq in broken:
            raise RuntimeError("broken")

    if which == "doorbells":
        bell: Any = WakeDispatcher(db, notifier, policy=WakePolicy())
        bell.on_message = on_message
        task = alive.start(which, 60, bell.run())
    else:

        class Bell(DoorbellCore):
            async def flush(self) -> bool:
                return False

        bell = Bell.__new__(Bell)
        bell.db, bell.on_message = db, on_message
        task = alive.start(which, 60, bell._pump(notifier))
    [part] = hub.parts
    try:
        while not part.heard:
            await SLEEP(0.05)

        async def say(seq: int) -> bool:
            for tap in list(notifier._taps):  # noqa: SLF001
                tap.queue.put_nowait(("message", {"seq": seq}))
            while seq not in seen:
                await SLEEP(0.01)
            await SLEEP(0.05)
            part.heard = False
            await SLEEP(1.3)  # the passes after it, with nothing to do
            return part.heard

        assert await say(1) and await say(2) and await say(3)
        await say(4)
        assert not await say(5), "three in a row and it still says that it works"
        assert await say(6)
    finally:
        task.cancel()
        await db.close()


async def test_a_wake_step_that_fails_once_a_minute_is_not_hidden_by_the_passes_between(
    monkeypatch,
):
    """The dispatcher looks for mail that was never rung once a minute, and tries a failed wake again after one; it ticks every
    second. One agent whose wake always fails is one bad row; three with not one good between are a broken doorbell."""
    from hub.db.conn import Database
    from hub.db.migrate import migrate, seed
    from hub.delivery import wake

    db = await Database.open(":memory:")
    await migrate(db)
    await seed(db)
    at = [1_800_000_000.0]
    d = wake.WakeDispatcher(db, wake.Notifier(), policy=wake.WakePolicy())
    d._now = lambda: at[0]

    async def broken(*_: Any) -> Any:
        raise RuntimeError("broken")

    assert await d.tick()
    at[0] += 61
    with monkeypatch.context() as m:
        m.setattr(wake.Limits, "is_paused", broken)
        assert not await d.tick()
    at[0] += 1
    assert not await d.tick(), "nothing was due, and the last look had failed"
    at[0] += 61
    assert await d.tick()

    async def works(_: str) -> None: ...

    for n, well in enumerate((True, True, False), start=1):
        assert not await d._guarded(f"agent{n}", broken)
        assert not await d._guarded(f"agent{n}", broken)
        assert await d.tick() is well, n
    assert await d._guarded("agent9", works) and await d.tick()
    await db.close()


async def test_a_stopped_hub_is_not_kept_in_memory(tmp_path):
    """FastAPI caches endpoint functions for the life of the process: one that closes over the app kept each hub ever made."""
    kept = []
    for n in range(2):
        app = create_app(Settings(db_path=str(tmp_path / f"{n}.db"), reaper_interval_s=0))
        async with app.router.lifespan_context(app):
            pass
        kept.append(weakref.ref(app))
        del app
    gc.collect()
    assert kept[0]() is None


@pytest.mark.guard
def test_no_loop_is_started_past_alive():
    """A new background task is started with alive.start, or is listed above with the reason why not."""
    found: dict[str, int] = {}
    for p in HUB.rglob("*.py"):
        n = sum(
            isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "create_task"
            for node in ast.walk(ast.parse(p.read_text()))
        )
        if n:
            found[p.relative_to(HUB).as_posix()] = n
    assert found == OTHER_TASKS


async def test_a_loop_that_never_beats_is_late_by_itself():
    now = [0.0]
    hub = alive.open_hub()
    hub.clock = lambda: now[0]
    task = alive.start("new loop", 60, SLEEP(3600))  # type: ignore[arg-type]
    assert hub.report()["status"] == "ready" and not hub.heard_all()
    now[0] = 61.0
    assert [p["part"] for p in hub.report()["late"]] == ["new loop"]
    task.cancel()


async def test_a_loop_that_ends_is_late_at_once_and_one_that_is_not_set_up_is_not():
    hub = alive.open_hub()

    async def dies() -> None:
        raise KeyError("x")

    async def not_set_up() -> None:
        return

    alive.start("dead", 3600, dies())
    alive.start("not set up", 3600, not_set_up())
    alive.follow("server", asyncio.create_task(not_set_up()))
    await SLEEP(0.01)
    out = hub.report()
    assert {p["part"] for p in out["late"]} == {"dead", "server"}
    assert out["not_running"] == ["not set up"] and "not set up" not in out["not_heard_yet"]


async def test_each_late_part_says_what_would_cure_it():
    now = [0.0]
    hub = alive.open_hub()
    hub.clock = lambda: now[0]
    tasks = [
        alive.start("rules", 60, SLEEP(3600)),  # type: ignore[arg-type]
        alive.start("disk", 60, SLEEP(3600), repair="none"),  # type: ignore[arg-type]
    ]
    now[0] = 61.0
    got = {p["part"]: p["repair"] for p in hub.report()["late"]}
    assert got == {"rules": "restart", "disk": "none"}
    for t in tasks:
        t.cancel()


async def test_a_loop_that_returned_is_named_for_good_and_keeps_nothing_else_waiting():
    now = [0.0]
    hub = alive.open_hub()
    hub.clock = lambda: now[0]

    async def returns() -> None:
        return

    alive.start("bridge", 60, returns())
    await SLEEP(0.01)
    now[0] = 10_000.0
    out = hub.report()
    assert out["status"] == "ready" and out["late"] == [] and out["not_running"] == ["bridge"]
    assert hub.heard_all()  # nobody waits for its first pass


async def test_a_server_that_closes_while_the_hub_stops_is_no_error(caplog):
    hub = alive.open_hub()
    stop = asyncio.Event()

    async def server() -> None:
        await stop.wait()

    async def breaks() -> None:
        await stop.wait()
        raise KeyError("x")

    alive.follow("public endpoint", asyncio.create_task(server()))
    alive.start("a loop", 60, breaks())
    hub.stopping = True
    stop.set()
    await SLEEP(0.01)
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert errors == ["a loop has ended"]  # a real error is still said


async def test_a_service_that_is_not_ours_is_named_and_does_not_count():
    now = [0.0]
    hub = alive.open_hub()
    hub.clock = lambda: now[0]
    task = alive.start("replies from Slack", 60, SLEEP(3600), outside=True)  # type: ignore[arg-type]
    now[0] = 61.0
    out = hub.report()
    assert out["status"] == "ready" and [p["part"] for p in out["late_elsewhere"]] == [
        "replies from Slack"
    ]
    task.cancel()


async def test_a_loop_started_inside_another_beats_for_itself():
    hub = alive.open_hub()

    async def inner() -> None:
        alive.beat()
        await SLEEP(3600)

    async def outer() -> None:
        await alive.start("inner", 60, inner())

    task = alive.start("outer", 60, outer())
    await SLEEP(0.01)
    assert {p.name: p.heard for p in hub.parts} == {"outer": False, "inner": True}
    task.cancel()


async def test_readyz_does_not_wait_for_a_locked_database_and_names_it(tmp_path, monkeypatch):
    monkeypatch.setattr(alive, "PROBE_LIMIT_S", 1.0)
    monkeypatch.setattr(alive, "PROBE_S", 0.2)
    app = create_app(Settings(db_path=str(tmp_path / "hub.db")))
    async with app.router.lifespan_context(app):
        await app.state.db.conn.execute("PRAGMA busy_timeout=100")
        other = sqlite3.connect(tmp_path / "hub.db", isolation_level=None)
        await SLEEP(0.5)
        other.execute("BEGIN IMMEDIATE")
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as c:
                await SLEEP(1.6)
                got = await asyncio.wait_for(c.get("/readyz"), 0.5)
                assert got.status_code == 503
                assert "database writes" in [p["part"] for p in got.json()["late"]]
                assert (await c.get("/healthz")).status_code == 200  # a deploy is not rolled back
        finally:
            other.rollback()
            other.close()


async def test_a_disk_that_is_nearly_full_is_named(tmp_path, monkeypatch):
    monkeypatch.setattr(alive, "MIN_FREE", 1 << 62)
    hub = alive.open_hub()
    [task] = [alive.start("disk", 0.1, alive._disk(tmp_path, 0.01))]
    await SLEEP(0.2)
    assert [p["part"] for p in hub.report()["late"]] == ["disk"]
    monkeypatch.setattr(alive, "MIN_FREE", 1)
    await SLEEP(0.1)
    assert hub.report()["status"] == "ready"
    task.cancel()


async def test_no_off_site_alarm_is_said_at_the_start_and_on_readyz(tmp_path, caplog):
    app = create_app(Settings(_env_file=None, db_path=str(tmp_path / "hub.db")))  # type: ignore[call-arg]
    with caplog.at_level("WARNING", logger="hub.deadman"):
        async with app.router.lifespan_context(app):
            await SLEEP(0.1)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as c:
                assert (await c.get("/readyz")).json()["off_site_alarm"] == deadman.OFF
    assert deadman.OFF.startswith("no off-site alarm")


async def test_stopping_the_hub_on_purpose_sends_nothing(tmp_path, monkeypatch):
    """A deploy cancels every loop: none of that is a fault, and what is held stays held."""
    sent: list[str] = []

    class Push:
        async def ready(self) -> bool:
            return True

        async def send(self, push_id, text, at, critical) -> None:
            sent.append("held" if at else text)

        async def cancel(self, push_id) -> None:
            sent.append("cancel")

    monkeypatch.setattr("hub.app.NtfyPush", lambda *a, **k: Push())
    settings = Settings(_env_file=None, db_path=str(tmp_path / "hub.db"), deadman="on")  # type: ignore[call-arg]
    for _ in range(3):
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            await SLEEP(0.1)
    assert sent == ["held"]


async def test_a_normal_stop_of_the_hub_logs_no_error_for_the_public_endpoint(tmp_path, caplog):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    where = str(tmp_path / "hub.db")
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        db_path=where,
        public_enabled=True,
        public_port=port,
        public_base_url="https://hub.example",
    )
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        await SLEEP(0.2)
        assert "public endpoint" in [p.name for p in app.state.alive.parts]
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == []
