"""The upkeep of hub.db (hub/db/upkeep.py) and the counted refusals (hub/auth/denials.py), on the real app."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from hub.app import create_app
from hub.auth import denials
from hub.config import Settings
from hub.db import upkeep
from ops import measure

DENIED = "SELECT target, detail FROM audit_log WHERE action='auth.deny' ORDER BY rowid"


def made(tmp_path):
    return create_app(
        Settings(_env_file=None, db_path=str(tmp_path / "hub.db"), reaper_interval_s=0, wake_enabled=False)  # type: ignore[call-arg]
    )  # fmt: skip


async def refused(app, times: int, path: str = "/v1/agents") -> None:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        for _ in range(times):
            assert (await c.get(path)).status_code == 401


async def test_the_same_refusal_over_and_over_is_twenty_rows_and_one_count(tmp_path):
    clock = [0.0]
    app = made(tmp_path)
    async with app.router.lifespan_context(app):
        db = app.state.db
        app.state.denials = denials.Denials(lambda: clock[0])
        await refused(app, 50)
        await refused(app, 1, "/v1/rooms")  # another path has its own hour
        assert len(await db.fetchall(DENIED)) == denials.ROWS + 1
        clock[0] = denials.WINDOW_S - 1
        await upkeep.settle(db, app.state.denials)
        assert len(await db.fetchall(DENIED)) == denials.ROWS + 1  # the hour is not over
        clock[0] = denials.WINDOW_S
        await upkeep.settle(db, app.state.denials)
        rows = await db.fetchall(DENIED)
        last = json.loads(rows[-1]["detail"])
        assert len(rows) == denials.ROWS + 2 and rows[-1]["target"] == "/v1/agents"
        assert last["more"] == 30 and last["reason"] == "missing_or_malformed_header"
        await refused(app, 1)  # a new hour: a row of its own again
        assert len(await db.fetchall(DENIED)) == denials.ROWS + 3
    # the daily number is the whole number
    c = sqlite3.connect(tmp_path / "hub.db")
    t = datetime.now(UTC)
    got = measure.refusals(c, t - timedelta(hours=1), t + timedelta(hours=1))
    c.close()
    assert got == {"n": 52, "why": {"missing_or_malformed_header": 52}}


async def test_a_hub_that_stops_writes_what_it_had_counted(tmp_path):
    app = made(tmp_path)
    async with app.router.lifespan_context(app):
        await refused(app, 25)
    c = sqlite3.connect(tmp_path / "hub.db")
    details = [json.loads(d) for _, d in c.execute(DENIED)]
    c.close()
    assert len(details) == denials.ROWS + 1 and details[-1]["more"] == 5


async def test_counts_that_cannot_be_written_are_kept(tmp_path, monkeypatch):
    app = made(tmp_path)
    async with app.router.lifespan_context(app):
        db, counted = app.state.db, app.state.denials
        await refused(app, 25)

        async def full(*args) -> None:
            raise sqlite3.OperationalError("database or disk is full")

        with monkeypatch.context() as m:
            m.setattr(denials, "audit", full)
            with pytest.raises(sqlite3.OperationalError):
                await upkeep.settle(db, counted, every=True)
        await refused(app, 2)
        await upkeep.settle(db, counted, every=True)
        rows = await db.fetchall(DENIED)
        assert json.loads(rows[-1]["detail"])["more"] == 7


def test_made_up_paths_do_not_fill_the_memory(monkeypatch):
    monkeypatch.setattr(denials, "MAX_KEYS", 50)
    d = denials.Denials(lambda: 0.0)
    own = sum(d.own_row(None, "::1", f"/x{i}", "unknown_token") for i in range(500))
    assert own == 50 + denials.ROWS and len(d._seen) == 51
    [seen] = d.take(every=True).values()
    assert own + seen.more == 500


async def test_the_planner_gets_its_numbers_and_starts_at_the_small_table(tmp_path):
    app = made(tmp_path)
    async with app.router.lifespan_context(app):
        db = app.state.db
        async with db.write() as c:
            await c.executemany(
                "INSERT INTO audit_log(id, at, action, target) VALUES (?,?,?,?)",
                [(f"a{i}", "2027-01-01T00:00:00Z", "mcp.send", f"t{i}") for i in range(3000)],
            )
        await upkeep.optimize(db)
        [n] = await db.fetchall("SELECT COUNT(*) AS n FROM sqlite_stat1 WHERE tbl='audit_log'")
        assert n["n"] >= 1
        assert (await db.fetchone("SELECT COUNT(*) AS n FROM audit_log WHERE action='mcp.send'"))["n"] == 3000  # fmt: skip
        await upkeep.optimize(db)  # again: nothing to do, no error


async def test_the_loop_optimizes_after_a_start_and_then_once_a_day(monkeypatch):
    clock, ran = [0.0], []

    class Stop(Exception):
        pass

    async def nap(s: float) -> None:
        clock[0] += s
        if clock[0] > 2.5 * upkeep.DAY_S:
            raise Stop

    async def note(db) -> None:
        ran.append(clock[0])

    monkeypatch.setattr(upkeep.asyncio, "sleep", nap)
    monkeypatch.setattr(upkeep, "optimize", note)
    with pytest.raises(Stop):
        await upkeep.loop(None, denials.Denials(), lambda: clock[0])  # type: ignore[arg-type]
    assert ran == [upkeep.FIRST_S + d * upkeep.DAY_S for d in range(3)]


def test_every_version_of_sqlite_looks_at_all_tables_and_an_old_one_too(tmp_path):
    """Ubuntu 24.04 has SQLite 3.45: there `PRAGMA optimize` leaves out the tables that this connection has not read from."""
    assert upkeep.statements((3, 45, 1)) == upkeep.OLDER
    assert upkeep.statements((3, 46, 0)) == upkeep.OPTIMIZE
    for statements in {upkeep.OLDER, upkeep.statements()}:
        c = sqlite3.connect(tmp_path / f"{len(statements)}.db", isolation_level=None)
        for table in ("a", "b"):
            c.execute(f"CREATE TABLE {table}(x)")
            c.execute(f"CREATE INDEX {table}_x ON {table}(x)")
            c.executemany(f"INSERT INTO {table} VALUES (?)", [(n,) for n in range(3000)])
        c.close()
        c = sqlite3.connect(tmp_path / f"{len(statements)}.db", isolation_level=None)
        for sql in statements:
            c.execute(sql)
        assert {t for (t,) in c.execute("SELECT DISTINCT tbl FROM sqlite_stat1")} == {"a", "b"}
        assert c.execute("PRAGMA analysis_limit").fetchone()[0] == 0  # the connection is as it was
        c.close()
