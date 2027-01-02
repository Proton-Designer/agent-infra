"""The clock jumped (hub/clockguard.py, phase 5 J5): for a day nothing is deleted, archived or expired, said once."""

from __future__ import annotations

import ast
import asyncio
import importlib
import re
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest

from hub import clockguard
from hub.config import Settings
from hub.db import migrate
from hub.db.conn import Database
from hub.messages import system_posts

SLEEP = asyncio.sleep
DAY, YEAR = 86400.0, 365 * 86400.0


class Clocks:
    def __init__(self) -> None:
        self.wall, self.up = 1_800_000_000.0, 5_000.0

    def pass_time(self, seconds: float) -> None:  # the Mac's sleep too: both count it
        self.wall, self.up = self.wall + seconds, self.up + seconds


@pytest.fixture
async def db(tmp_path) -> AsyncIterator[Database]:
    d = await Database.open(str(tmp_path / "hub.db"))
    await migrate.migrate(d)
    await migrate.seed(d)
    async with d.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at)"
            " VALUES ('ayman','human','permanent','owner','2026-01-01T00:00:00.000Z')"
        )
    yield d
    await d.close()


def guard(db: Database, clocks: Clocks, boot: str = "one") -> clockguard.Guard:
    return clockguard.Guard(db, wall=lambda: clocks.wall, mono=lambda: clocks.up, boot=boot)


async def notices(db: Database) -> list[str]:
    rows = await db.fetchall("SELECT body FROM messages WHERE body LIKE '%clock%'")
    return [r["body"] for r in rows]


async def test_time_that_passes_and_a_mac_that_sleeps_hold_nothing(db):
    clocks = Clocks()
    g = guard(db, clocks)
    assert await g.holds() is False
    for seconds in (60, 3 * DAY, 500):
        clocks.pass_time(seconds)
        assert await g.holds() is False
    clocks.wall += 500  # under the limit: a clock that was a little off
    assert await g.holds() is False and await notices(db) == []


@pytest.mark.parametrize("jump", [YEAR, -YEAR, 3600.0])
async def test_a_jump_holds_for_a_day_of_real_time_and_is_said_once(db, jump):
    clocks = Clocks()
    g = guard(db, clocks)
    await g.holds()
    clocks.wall += jump
    assert await g.holds() is True
    clocks.pass_time(DAY - 60)
    assert await g.holds() is True
    assert (
        len(await notices(db)) == 1 and "For 24 hours nothing is deleted" in (await notices(db))[0]
    )
    clocks.pass_time(120)
    assert await g.holds() is False


async def test_a_restart_keeps_the_hold_and_a_jump_while_the_hub_was_down_is_seen(db):
    clocks = Clocks()
    await guard(db, clocks).holds()
    clocks.pass_time(600)  # the hub is down
    clocks.wall += YEAR
    assert await guard(db, clocks).holds() is True
    clocks.pass_time(3600)
    assert await guard(db, clocks, boot="two").holds() is True  # still held after the Mac restarted
    assert len(await notices(db)) == 1


async def test_another_boot_says_nothing_about_a_jump(db):
    clocks = Clocks()
    await guard(db, clocks).holds()
    clocks.wall += 10 * DAY  # the Mac was off
    clocks.up = 100.0
    assert await guard(db, clocks, boot="two").holds() is False


async def test_the_owner_can_say_the_time_is_right(db):
    clocks = Clocks()
    g = guard(db, clocks)
    await g.holds()
    assert await clockguard.lift(db) is False
    clocks.wall += YEAR
    assert await g.holds() is True
    assert await clockguard.lift(db) is True
    assert await g.holds() is False  # the running hub sees it at its next pass


async def test_a_notice_that_cannot_be_sent_is_tried_again_and_the_hold_stands(db, monkeypatch):
    clocks = Clocks()
    g = guard(db, clocks)
    await g.holds()
    real = system_posts.dispatch_owner

    async def fails(*a, **k):
        raise OSError("no room for it")

    monkeypatch.setattr(system_posts, "dispatch_owner", fails)
    clocks.wall += YEAR
    assert await g.holds() is True and await notices(db) == []
    monkeypatch.setattr(system_posts, "dispatch_owner", real)
    again = guard(db, clocks)  # also after a restart
    assert await again.holds() is True and await again.holds() is True
    assert len(await notices(db)) == 1


async def test_outside_a_hub_nothing_is_held():
    assert await clockguard.holds() is False


# each loop that takes things away by their age: (module, the step that does it, the loop itself)
LOOPS = [
    ("hub.console.retention", "run", lambda m, s: m.retention_loop(s, 0.01)),
    ("hub.oauth.families", "sweep", lambda m, s: m.loop(None, None)),
]


@pytest.mark.parametrize("module,step,loop", LOOPS, ids=[x[0] for x in LOOPS])
@pytest.mark.parametrize("held", [True, False])
async def test_a_loop_that_takes_things_away_asks_first(tmp_path, monkeypatch, module, step, loop, held):  # fmt: skip
    mod, ran = importlib.import_module(module), []

    async def took(*a, **k):
        ran.append(1)
        return {}

    async def holds() -> bool:
        return held

    async def fast(delay: float, *a) -> None:
        await SLEEP(0.01)

    monkeypatch.setattr(mod, step, took)
    monkeypatch.setattr(clockguard, "holds", holds)
    monkeypatch.setattr(asyncio, "sleep", fast)
    settings = Settings(_env_file=None, db_path=str(tmp_path / "hub.db"))  # type: ignore[call-arg]
    task = asyncio.create_task(loop(mod, SimpleNamespace(db=None, settings=settings)))
    await SLEEP(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert bool(ran) is not held


def hold(monkeypatch, held: bool) -> None:
    async def holds() -> bool:
        return held

    monkeypatch.setattr(clockguard, "holds", holds)


@pytest.mark.parametrize("held", [True, False])
async def test_a_held_reap_pass_expires_and_deletes_nothing_and_does_the_rest(db, monkeypatch, held):  # fmt: skip
    from hub.delivery import reaper

    async with db.write() as c:
        await c.execute(
            "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at, expires_at)"
            " VALUES ('old','claude_code','permanent','local','2026-01-01T00:00:00.000Z','2026-01-02T00:00:00.000Z')"
        )
        await c.execute(
            "INSERT INTO rule_audit(id, at, actor, action, object_kind, object_id)"
            " VALUES ('1','2000-01-01T00:00:00.000Z','x','set','rule','r')"
        )
    swept = []

    async def sweep_stale() -> list[str]:
        swept.append(1)
        return []

    async def nothing(*a, **k) -> None:
        pass

    hold(monkeypatch, held)
    notifier = SimpleNamespace(publish=nothing, emit=nothing)
    reaped = await reaper.reap_once(db, notifier, SimpleNamespace(sweep_stale=sweep_stale))  # type: ignore[arg-type]
    assert reaped == ([] if held else ["old"]) and swept == [1]
    assert len(await db.fetchall("SELECT 1 FROM rule_audit")) == (1 if held else 0)


@pytest.mark.parametrize("held", [True, False])
async def test_the_team_sweep_keeps_cards_and_uploads_while_held(tmp_path, monkeypatch, held):
    from hub.app import create_app
    from hub.messages import attachments
    from hub.teams import cardtruth, sweep

    ran: list[str] = []

    async def junk(*a, **k) -> None:
        ran.append("cards")

    async def uploads(*a, **k) -> None:
        ran.append("uploads")

    monkeypatch.setattr(cardtruth, "archive_junk", junk)
    monkeypatch.setattr(attachments, "sweep_pending", uploads)
    settings = Settings(_env_file=None, db_path=str(tmp_path / "hub.db"), reaper_interval_s=0)  # type: ignore[call-arg]
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert isinstance(app.state.clock_guard, clockguard.Guard)
        hold(monkeypatch, held)
        await sweep.sweep_once(app.state)
        assert ran == ([] if held else ["cards", "uploads"])


async def test_the_app_opens_the_guard_before_its_loops_start(tmp_path, monkeypatch):
    from hub import app as app_module

    seen: list[object] = []

    async def reaper_loop(*a, **k) -> None:
        seen.append(clockguard._GUARD.get())
        await SLEEP(3600)

    monkeypatch.setattr(app_module, "reaper_loop", reaper_loop)
    settings = Settings(_env_file=None, db_path=str(tmp_path / "hub.db"))  # type: ignore[call-arg]
    app = app_module.create_app(settings)
    async with app.router.lifespan_context(app):
        await SLEEP(0.05)
        assert seen == [app.state.clock_guard]


# ------------------------------------------------------------------------------- no delete by age is forgotten

ROOT = Path(__file__).resolve().parents[1]
# a function that deletes by age -> the function on its way that asks the guard
GUARDED = {
    "hub/agents/chat_ties.py:_seen": "hub/agents/chat_ties.py:note",
    "hub/console/retention.py:purge_redteam_dms": "hub/console/retention.py:retention_loop",
    "hub/delivery/reaper.py:reap_once": "hub/delivery/reaper.py:reap_once",
    "hub/items/store.py:purge": "hub/board.py:clean",
    "hub/messages/attachments.py:sweep_pending": "hub/teams/sweep.py:sweep_once",
    "hub/sorter/service.py:clean": "hub/sorter/service.py:clean",
    "hub/sources/queue.py:purge": "hub/collectors/loop.py:_purge",
    "hub/trust/service.py:purge_taps": "hub/trust/service.py:sweep",
}
# what stays unguarded, and why losing it early does no harm
KEPT_ON = {
    "hub/board.py:replies": "one marker row, not deleted by its age",
    "hub/bridges/email_bridge.py:poll_once": "which mails were seen and sent, so none goes twice",
    "hub/bridges/slack_bridge.py:poll_once": "which messages were seen",
    "hub/delivery/plan.py:record_series": "readings of the plan's usage",
    "hub/delivery/queue.py:turn": "an agent's unfinished turn",
    "hub/delivery/quota.py:release": "holds already released",
    "hub/delivery/signed_out.py:lapse": "a marker; lapsing only lets a ring go again",
    "hub/facts/service.py:activate": "the same row, written anew",
    "hub/gates/evidence.py:add": "the ledger of test runs, at a report",
    "hub/gates/recorder.py:sweep": "the recorder's own markers",
    "hub/gates/service.py:check": "counters of the gates",
    "hub/mcp/handed.py:count": "daily numbers of history-once; losing old ones costs only their history",
    "hub/messages/breaks.py:_forget": "counters of the loop breaker",
    "hub/messages/say_once.py:bad": "when an alarm was last told; without it one message comes once more",
    "hub/messages/service.py:_insert": "ids of sends, so a repeat is known",
    "hub/news/service.py:collect": "a cache of a news feed",
    "hub/oauth/service.py:register_client": "client registrations that ran out, at a request",
    "hub/os/pin.py:check": "counters of PIN tries",
    "hub/teams/directive_files.py:purge": "uploads never attached, at an upload",
    "hub/teams/sleep.py:note": "lines of a practice log",
}
_BY_AGE = re.compile(r"<=? ?\?|< ?datetime|<=? ?:\w")


def _functions(path: str) -> dict[str, str]:
    source = (ROOT / path).read_text()
    return {
        n.name: ast.get_source_segment(source, n) or ""
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
    }


def _deletes_by_age() -> set[str]:
    found = set()
    for file in (ROOT / "hub").rglob("*.py"):
        for fn in ast.walk(ast.parse(file.read_text())):
            if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
                said = " ".join(n.value for n in ast.walk(fn) if isinstance(n, ast.Constant) and isinstance(n.value, str))  # fmt: skip
                if "DELETE FROM" in said and _BY_AGE.search(said):
                    found.add(f"{file.relative_to(ROOT).as_posix()}:{fn.name}")
    return found


@pytest.mark.guard
def test_every_delete_by_age_asks_the_guard_or_says_why_not():
    assert _deletes_by_age() == set(GUARDED) | set(KEPT_ON), "guard it, or list it with its reason"
    for asker in GUARDED.values():
        path, name = asker.split(":")
        assert "clockguard.holds()" in _functions(path)[name], asker
