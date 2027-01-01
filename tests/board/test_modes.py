"""Off is as before, shadow is silent, and the new tables go onto a hub that is in use without touching what is there."""

from __future__ import annotations

import re
import sys
from collections import Counter
from datetime import timedelta
from pathlib import Path

import aiosqlite
import pytest

from hub import clockguard
from hub.db import migrate
from hub.db.conn import Database
from hub.db.util import now as utc_now
from tests.board.conftest import (
    MIN,
    NEW_TABLES,
    OWNER,
    WORD,
    House,
    event,
    local,
    mail,
    move,
    routes,
)
from tests.collectors.conftest import FRIEND, STRANGER

KEYS = ("collect_critical_words", "collect_named_people", "trust_mode")  # what the tests set


async def traffic(h: House, until) -> None:
    """A day with a bit of everything."""
    await h.state("collect_critical_words", ["board"])
    await h.state("collect_named_people", ["bluekite.example"])
    await h.nap(local(10, 10))
    h.events.extend([event("e1", local(15), f"Board call {WORD}"), event("e2", local(16), WORD)])
    h.google.deliver(mail(f"{WORD} contract", FRIEND))
    h.google.deliver(mail(f"{WORD} lease", STRANGER))
    h.google.deliver(mail("Your flight AB1234 on Feb 10: gate C40, departs 9:00 PM"))
    await h.say(OWNER, "Blue Kite is over\nstop alerts for the shop\nABC123 yes")
    await h.nap(local(12))
    h.google.deliver(mail("Gate change: flight AB1234 on Feb 10 now leaves from gate C42"))
    move(h.events[0], local(17), h.now)
    h.events[1]["status"] = "cancelled"
    await h.say("alpha", "the lease is signed, so I told everybody about it this morning")
    h.google.dead.add("g1")
    await h.nap(until)


async def rows(h: House) -> dict[str, int]:
    return {t: await h.count(t) for t in NEW_TABLES}


async def messages(h: House) -> list[tuple[str, str]]:
    return [
        (r["room_id"], r["sender_id"])
        for r in await h.db.fetchall("SELECT room_id, sender_id FROM messages ORDER BY seq")
    ]


@pytest.mark.guard
async def test_the_list_of_new_tables_is_whole():
    """What the tests below look at is what the four migrations make."""
    made = set()
    for f in migrate.MIGRATIONS_DIR.glob(
        "07[1-4]_*.sql"
    ):  # 071 to 074: later ones are not these parts
        text = re.sub(r"--.*", "", f.read_text())
        made |= set(re.findall(r"CREATE TABLE (?:IF NOT EXISTS )?(\w+)", text))
        assert not re.search(r"\b(ALTER|DROP) ", text), f.name  # only ever added to
    assert made == set(NEW_TABLES)


async def test_off_means_off(open_at):
    """Every mode at its default for a day: as a hub without these parts."""
    async with open_at(local(10), mode="off") as h:
        async with h.db.write() as c:  # the default, not the word
            await c.execute("DELETE FROM hub_state WHERE key='trust_mode'")
        keys = {r["key"] for r in await h.db.fetchall("SELECT key FROM hub_state")}
        said, there = await messages(h), await rows(h)
        assert {t for t, n in there.items() if n} == {"fact_subjects", "fact_aliases"}  # he himself
        await traffic(h, local(9, day=11))
        assert await rows(h) == there
        assert (await messages(h))[len(said) :] == [("dm:ayman:bravo", OWNER), ("dm:alpha:bravo", "alpha")]  # fmt: skip
        assert h.push.phone == [] and h.push.held == {} and h.push.sends == [] and h.rings == []
        assert h.google.calls == []  # Google is not even asked
        new = {r["key"] for r in await h.db.fetchall("SELECT key FROM hub_state")} - keys
        assert new <= set(KEYS)  # over a night: not even the cleanup leaves a mark
        for who in (OWNER, "alpha"):
            for method, path in (
                ("GET", "/v1/facts"), ("GET", "/v1/facts/questions"), ("GET", "/v1/facts/subject/x"),
                ("GET", "/v1/items/mine"), ("GET", "/v1/items/routes"), ("GET", "/v1/trust"),
                ("GET", "/v1/trust/taps"), ("GET", "/v1/trust/speakers"),
            ):  # fmt: skip
                assert (await h.call(who, method, path)).status_code == 404, path
            for path in ("/v1/items/report", "/v1/facts", "/v1/facts/forget", "/v1/items/x/accept"):
                assert (await h.call(who, "POST", path, turn=1)).status_code in (404, 422), path


async def test_off_takes_no_write_turn_on_the_database(open_at, monkeypatch):
    """The review of 29 Dec: a loop that wrote every 30 s with every part off."""
    async with open_at(local(10), mode="off") as h:
        await h.run(h.now + MIN)
        wrote = []
        real = Database.write

        def write(self):
            frame = sys._getframe(1)
            wrote.append(f"{Path(frame.f_code.co_filename).name}:{frame.f_code.co_name}")
            return real(self)

        monkeypatch.setattr(Database, "write", write)
        await h.run(h.now + 5 * MIN)
        await h.nap(local(9, day=11))
        assert wrote == []


async def test_switched_off_again_what_is_owed_is_done_and_then_nothing_is_written(h, monkeypatch):
    """What the push service holds is withdrawn and turns are taken back, also when it was not reached at first; after that no
    write turn. Switched on again, the reminder is back and what he said meanwhile is no answer."""
    await routes(h, "alpha")
    h.agents["alpha"].up = False
    await h.state("collect_critical_words", ["board"])
    h.events.append(event("e1", local(15), "Board call"))
    h.google.deliver(mail("contract", FRIEND))
    await h.run(h.now + 3 * MIN)
    assert len(h.push.held) == 3 and [t["ended_at"] for t in await h.turns()] == [None]
    h.push.down = True
    modes = ("items_sender_mode", "owners_mode", "facts_mode", "collect_gmail_mode", "collect_calendar_mode", "trust_mode")  # fmt: skip
    for key in modes:
        await h.state(key, "off")
    await h.run(h.now + 2 * MIN)
    assert len(h.push.held) == 3 and all(t["ended_at"] for t in await h.turns())
    h.push.down = False
    await h.run(h.now + 2 * MIN)
    assert not h.push.held and await h.count("item_outbox") == 3
    await h.say(OWNER, "stop alerts")
    wrote = []
    real = Database.write
    with monkeypatch.context() as m:
        m.setattr(Database, "write", lambda self: wrote.append(1) or real(self))
        await h.run(h.now + 5 * MIN)
    assert wrote == []
    for key in modes:
        await h.state(key, "on")
    await h.run(h.now + 3 * MIN)
    assert len(h.push.held) == 3 and not await h.board.sender.stopped()


async def test_with_only_the_quiet_push_out_it_is_withdrawn_when_switched_off(h):
    assert await h.count("item_outbox") == 0 and list(h.push.held) == ["hub-quiet"]
    await h.state("items_sender_mode", "off")
    await h.run(h.now + MIN)
    assert not h.push.held


async def test_shadow_means_silent(open_at):
    async with open_at(local(10), mode="shadow") as h:
        async with h.db.write() as c:  # his list and a venture were set before
            await c.execute(
                "INSERT INTO item_routes(area, position, agent_id, can) VALUES ('*',1,'alpha','[\"mail\"]')"
            )
        r = await h.call(OWNER, "POST", "/v1/facts/subjects", name="Blue Kite", kind="venture")
        assert r.status_code == 201
        await h.run(h.now + MIN)
        said = await messages(h)
        await traffic(h, local(9, day=11))
        assert (await messages(h))[len(said) :] == [("dm:ayman:bravo", OWNER), ("dm:alpha:bravo", "alpha")]  # fmt: skip
        assert h.push.phone == [] and h.push.held == {} and h.push.sends == [] and h.rings == []
        # what it would have done is there to be counted
        queue = await h.queue()
        assert {q["state"] for q in queue} <= {"shadow", "canceled", "expired"}
        n = Counter(q["purpose"] for q in queue)
        assert n["reminder"] and n["change"] and n["alarm"] and n["mail"]
        (turn,) = [t for t in await h.turns() if t["purpose"] == "shadow"]
        assert turn["agent_id"] == "alpha" and turn["ended_at"]
        row = await h.db.fetchone("SELECT value FROM hub_state WHERE key='facts_shadow'")
        assert row is not None and row["value"] == '{"saved": 1}'
        assert await h.count("facts") == 0
        status = await h.board.sender.status(h.now)
        assert status["mode"] == "shadow"


# ---- a hub that is in use
async def _schema(db: aiosqlite.Connection | Database) -> dict[str, str]:
    fetch = db.fetchall if isinstance(db, Database) else db.execute_fetchall
    return {
        r["name"]: r["sql"]
        for r in await fetch("SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL")
    }


async def _content(db: Database, tables: list[str]) -> dict[str, list[tuple]]:
    return {t: [tuple(r) for r in await db.fetchall(f'SELECT * FROM "{t}"')] for t in tables}


async def test_migration_on_a_hub_that_is_in_use(tmp_path, monkeypatch):
    old, parts = tmp_path / "old", tmp_path / "parts"  # before the four migrations, and with them
    for folder, last in ((old, 70), (parts, 74)):
        folder.mkdir()
        for f in migrate.MIGRATIONS_DIR.glob("*.sql"):
            if int(f.name[:3]) <= last:
                (folder / f.name).write_text(f.read_text())
    db = await Database.open(str(tmp_path / "hub.db"))
    with monkeypatch.context() as m:
        m.setattr(migrate, "MIGRATIONS_DIR", old)
        await migrate.migrate(db)
        await migrate.seed(db)
    at = utc_now()
    async with db.write() as c:
        for a, kind, tier in ((OWNER, "human", "owner"), ("alpha", "claude_code", "local")):
            await c.execute(
                "INSERT INTO agents(id, kind, lifecycle, trust_tier, created_at) VALUES (?,?,'permanent',?,?)",
                (a, kind, tier, at),
            )
        for i in range(20):
            await c.execute(
                "INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES (?,'room-ops','alpha',?,?)",
                (f"m{i}", f"line {i}", at),
            )
    before = await _schema(db)
    tables = [r["name"] for r in await db.fetchall("SELECT name FROM sqlite_master WHERE type='table'")]  # fmt: skip
    kept = [t for t in tables if t != "schema_migrations" and "fts" not in t]
    content = await _content(db, kept)
    with monkeypatch.context() as m:
        m.setattr(migrate, "MIGRATIONS_DIR", parts)
        await migrate.migrate(db)
    after = await _schema(db)
    assert {k: after.get(k) for k in before} == before
    added = {k for k in after if k not in before}
    new_tables = {k for k in added if after[k].lstrip().upper().startswith("CREATE TABLE")}
    assert new_tables == set(NEW_TABLES)
    on_old = [
        k
        for k in added - new_tables
        if re.search(r"\bON\s+(\w+)", after[k])[1] not in NEW_TABLES  # type: ignore[index]
    ]
    assert not [k for k in on_old if not after[k].upper().startswith("CREATE INDEX")]
    assert await _content(db, kept) == content
    await db.close()
    # going back = the parts off, or the old code: its own migrations find nothing to do and its writes still work
    db = await Database.open(str(tmp_path / "hub.db"))
    with monkeypatch.context() as m:
        m.setattr(migrate, "MIGRATIONS_DIR", old)
        await migrate.migrate(db)
    async with db.write() as c:
        await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, body, created_at) VALUES ('after','room-ops','alpha','x',?)",
            (at,),
        )
        await c.execute("DELETE FROM messages WHERE id='m1'")
        await c.execute("DELETE FROM agents WHERE id='nobody'")
    assert (await db.fetchone("PRAGMA integrity_check"))[0] == "ok"  # type: ignore[index]
    assert await db.fetchall("PRAGMA foreign_key_check") == []
    await db.close()


async def test_switching_off_takes_back_what_is_on_its_way(h):
    """Going back in one step: what the push service holds is withdrawn, the quiet push too, and a day later nothing came."""
    await h.state("collect_critical_words", ["board"])
    h.events.append(event("e", local(15), "Board call"))
    h.google.deliver(mail("Contract", FRIEND))
    await h.run(local(10, 5))
    assert len(h.push.held) == 3
    for key in ("facts_mode", "items_sender_mode", "owners_mode", "collect_gmail_mode",
                "collect_calendar_mode", "trust_mode"):  # fmt: skip
        await h.state(key, "off")
    await h.run(local(10, 6))
    assert h.push.held == {}
    kept = await rows(h)
    await h.nap(local(9, day=11))
    assert h.push.phone == [] and h.rings == [] and await rows(h) == kept


async def test_a_jumped_clock_puts_the_nights_work_off(h, monkeypatch):
    held = True

    async def holds() -> bool:
        return held

    async def last_night() -> str:
        row = await h.db.fetchone("SELECT value FROM hub_state WHERE key='board_nightly'")
        return row["value"] if row else ""

    monkeypatch.setattr(clockguard, "holds", holds)
    before, tomorrow = await last_night(), h.now + timedelta(days=1)
    await h.board.clean(tomorrow)
    assert await last_night() == before
    held = False
    await h.board.clean(tomorrow)
    assert await last_night() != before
