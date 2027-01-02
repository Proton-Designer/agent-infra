"""The day's numbers: taken from a real hub database, and a number that cannot be taken is None, never 0."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from datetime import UTC, datetime, timedelta

import pytest

from hub import alive
from hub.console import timefmt
from hub.db import conn
from hub.db.util import new_id
from ops import health, measure
from ops.__main__ import main as ops_main
from ops.paths import layout
from tests.auth.conftest import hub  # noqa: F401

START = datetime(2026, 12, 30, 6, 0, tzinfo=UTC)
END = START + timedelta(days=1)


def _at(s: float) -> str:
    return (START + timedelta(seconds=s)).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


async def _message(db, room: str, sender: str, s: float, mentions=(), kind="text") -> int:
    async with db.write() as c:
        cur = await c.execute(
            "INSERT INTO messages(id, room_id, sender_id, kind, body, mentions, created_at) VALUES (?,?,?,?,?,?,?)",
            (new_id(), room, sender, kind, "x", json.dumps(list(mentions)), _at(s)),
        )
        return cur.lastrowid


async def _read(db, room: str, agent: str, seq: int, s: float, kind="read") -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT INTO receipt_events(room_id, agent_id, kind, seq, at) VALUES (?,?,?,?,?)",
            (room, agent, kind, seq, _at(s)),
        )


def _open(hub) -> sqlite3.Connection:  # noqa: F811
    return sqlite3.connect(hub.app.state.settings.db_path)


async def _timer(db, agent: str, seq: int, sent: float, done: float, fired: str) -> None:
    async with db.write() as c:
        await c.execute(
            "INSERT OR REPLACE INTO ladder_items(seq, agent_id, sender_id, created_at, rung, fired, due_at, done_at)"
            " VALUES (?,?,'a',?,1,?,NULL,?)",
            (seq, agent, _at(sent), fired, _at(done)),
        )


@pytest.mark.asyncio
async def test_a_message_shown_in_the_window_counts_as_read_then(hub):  # noqa: F811
    for who in ("a", "channel", "bell"):
        await hub.make(who)
    room = "room-general"
    for who in ("channel", "bell"):
        seq = await _message(hub.db, room, who, 10)  # there from now on
        await _read(hub.db, room, who, seq, 20)
    async with hub.db.write() as c:  # its sessions report what they showed
        await c.execute("INSERT INTO hub_state(key, value, updated_at) VALUES ('displayed:channel', '[]', ?)", (_at(0),))  # fmt: skip
    one = await _message(hub.db, room, "a", 100, mentions=["channel", "bell"])
    for who in ("channel", "bell"):
        await _timer(hub.db, who, one, 100, 105, "1")
        await _read(hub.db, room, who, one, 2400)  # both call read_inbox 38 minutes later
    two = await _message(hub.db, room, "a", 200, mentions=["channel"])  # shown, never asked for
    await _timer(hub.db, "channel", two, 200, 260, "1,2,3,1")
    three = await _message(hub.db, room, "a", 300, mentions=["channel"])  # rung, not shown
    await _timer(hub.db, "channel", three, 300, 310, "1,2")
    await _read(hub.db, room, "channel", three, 2400)
    with _open(hub) as c:
        got = measure.delivery(c, START, END)
    # channel: 5 s and 60 s shown, 2100 s for the one only read; bell: 2300 s, its word is its read
    assert got == {**measure.spread([5, 60, 2100, 2300]), "unread": 0}


@pytest.mark.asyncio
async def test_delivery_counts_only_agents_that_were_there(hub):  # noqa: F811
    for who in ("a", "b", "gone"):
        await hub.make(who)
    room = "room-general"
    first = await _message(hub.db, room, "b", 10)  # b is there from now on
    await _read(hub.db, room, "b", first, 20)
    one = await _message(hub.db, room, "a", 100, mentions=["b", "gone", "ayman", "a"])
    await _read(hub.db, room, "b", one, 104, kind="delivered")  # delivered is not read
    await _read(hub.db, room, "b", one, 107)
    two = await _message(hub.db, room, "a", 200, mentions=["b"])  # read with a later one
    three = await _message(hub.db, room, "a", 210, mentions=["b"])
    await _read(hub.db, room, "b", three, 230)
    await _message(hub.db, room, "a", 300, mentions=["b"])  # read at last with the one of 10000
    await _message(hub.db, room, "a", 310, mentions=["b"], kind="system")  # nobody's to read
    await _message(hub.db, room, "a", 5000, mentions=["b"])  # b was last there long before
    await _message(hub.db, room, "a", 90000, mentions=["b"])  # the next day
    await _message(hub.db, room, "a", 7000, mentions=["b"], kind="task_update")  # rings nobody
    async with hub.db.write() as c:  # b in a long turn: no read and no message, but tool calls
        for i, s in enumerate((6900, 9950)):
            await c.execute(
                "INSERT INTO audit_log(id, at, agent_id, action) VALUES (?,?,'b','mcp.move_task')",
                (f"call{i}", _at(s)),
            )
    long = await _message(hub.db, room, "a", 10000, mentions=["b"])
    await _read(hub.db, room, "b", long, 11000)
    await _message(hub.db, room, "a", 11100, mentions=["b"])  # never read
    assert two
    got = measure.delivery(_open(hub), START, END)
    assert got == {"n": 5, "half": 30.0, "nine_of_ten": 10700.0, "unread": 1}


@pytest.mark.asyncio
async def test_rings_refusals_and_tables(hub):  # noqa: F811
    async with hub.db.write() as c:
        for i, (type_, ok, error) in enumerate(
            [("tmux", 1, None), ("tmux", 0, "pane_busy"), ("tmux", 0, "pane_busy"), ("suppressed", 0, "recently_seen")]
        ):  # fmt: skip
            await c.execute(
                "INSERT INTO wake_log(id, agent_id, type, at, ok, error) VALUES (?,?,?,?,?,?)",
                (f"w{i}", "x", type_, _at(i), ok, error),
            )
        for i, detail in enumerate(['{"reason": "revoked"}', '{"reason": "revoked"}', None, "[]"]):
            await c.execute(
                "INSERT INTO audit_log(id, at, action, detail) VALUES (?,?,'auth.deny',?)",
                (f"r{i}", _at(i), detail),
            )
    con = _open(hub)
    assert measure.rings(con, START, END) == {"tried": 3, "ok": 1, "not": {"pane_busy": 2}}
    assert measure.refusals(con, START, END) == {"n": 4, "why": {"revoked": 2, "?": 2}}
    biggest = measure.tables(con)
    assert len(biggest) == 10 and "messages" in biggest | {"messages": 0}
    assert not any(name.startswith(("idx_", "sqlite_autoindex")) for name in biggest)


@pytest.mark.asyncio
async def test_the_hub_writes_down_how_long_it_stood_still(hub):  # noqa: F811
    lag = alive.Lag()
    await alive._wait(0.01, lag)
    assert 0 <= lag.longest < 1 and lag.over_1s == 0
    asyncio.get_running_loop().call_soon(time.sleep, 0.3)  # something blocks the whole loop
    await alive._wait(0.01, lag)
    assert 0.2 < lag.longest < 1
    lag.add(2.5)
    first = lag.taken(None, "2026-12-30")
    lag.add(1.5)
    second = lag.taken(first, "2026-12-30")
    lag.add(0.1)
    for day in ("2026-12-31", "2027-01-01", "2027-01-02"):
        second = lag.taken(second, day)
    for wrong in ("damaged", "[1]", '{"x": 3}', '{"x": {"longest_ms": 1}}'):
        assert json.loads(lag.taken(wrong, "x")) == {"x": {"longest_ms": 0, "over_1s": 0}}
    assert json.loads(lag.taken("damaged", "x")) == {"x": {"longest_ms": 0, "over_1s": 0}}
    con = _open(hub)
    assert measure.stood_still(con, "2026-12-30") is None
    con.execute(
        "INSERT INTO hub_state(key, value, updated_at) VALUES ('loop_lag', ?, '')", (first,)
    )
    assert measure.stood_still(con, "2026-12-30") == {"longest_ms": 2500, "over_1s": 1}
    assert json.loads(second) == {
        "2026-12-31": {"longest_ms": 100, "over_1s": 0},
        "2027-01-01": {"longest_ms": 0, "over_1s": 0},
        "2027-01-02": {"longest_ms": 0, "over_1s": 0},
    }


@pytest.mark.asyncio
async def test_the_database_part_stores_it(hub):  # noqa: F811
    task = asyncio.create_task(alive._database(hub.db, 0.01))
    try:
        for _ in range(300):
            row = await hub.db.fetchone("SELECT value FROM hub_state WHERE key='loop_lag'")
            if row:
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
    assert row and set(json.loads(row[0])[timefmt.ymd(datetime.now(UTC).isoformat())]) == {
        "longest_ms",
        "over_1s",
    }


@pytest.mark.asyncio
async def test_the_self_tests_identity_may_ask_every_question(hub):  # noqa: F811
    token = await hub.make("selftest", scopes=["hub:read", "hub:send", "hub:tasks"])
    for name, where in measure.QUESTIONS.items():
        r = await hub.client.get(where, headers=hub.h(token))
        assert r.status_code == 200, (name, r.text)


def test_spread():
    assert measure.spread([]) == {"n": 0, "half": None, "nine_of_ten": None}
    assert measure.spread([5]) == {"n": 1, "half": 5, "nine_of_ten": 5}
    assert measure.spread(range(1, 11)) == {"n": 10, "half": 5.5, "nine_of_ten": 9}


def test_answers_and_the_public_door_are_unknown_when_refused():
    assert set(measure.answers("t", lambda url, token: (200, 12.34)).values()) == {12.3}
    assert set(measure.answers("t", lambda url, token: (403, 1.0)).values()) == {None}
    some = iter([(200, 10.0)] * 5 + [(0, 9999.0)] * 45)
    assert measure.answers("t", lambda url, token: next(some))["ready"] is None  # half is too few
    asked = []

    def door(url, token):
        asked.append((url, token))
        return 401, 400.0

    assert measure.public_door("https://x.test/", door) == 400.0
    assert asked == [("https://x.test/mcp", "")]  # never with a token
    assert measure.public_door("https://x.test", lambda u, t: (200, 1.0)) is None
    assert measure.public_door("", door) is None and len(asked) == 1


def test_the_day_is_a_whole_local_day():
    now = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
    day, start, end = measure.day_bounds(now)
    assert start.astimezone().strftime("%Y-%m-%d %H:%M") == f"{day} 00:00"
    assert end - start == timedelta(days=1) and end <= now < end + timedelta(days=1)


def test_one_line_a_day_ninety_kept_and_a_damaged_one_is_skipped(tmp_path):
    file = tmp_path / "measures.jsonl"
    for i in range(95):
        measure.keep(file, {"day": f"{START + timedelta(days=i):%Y-%m-%d}", "v": i})
    with file.open("a") as f:
        f.write('{"day": "2027-0')
    measure.keep(file, {"day": f"{START + timedelta(days=94):%Y-%m-%d}", "v": "again"})
    rows = measure.read(file)
    assert [r["v"] for r in rows] == [*range(5, 94), "again"]
    assert oct(os.stat(file).st_mode)[-3:] == "600"
    assert [p.name for p in tmp_path.iterdir()] == ["measures.jsonl"]


def test_a_database_that_cannot_be_read_costs_only_its_own_numbers(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("AGENT_INFRA_DATA", str(tmp_path / "d"))
    monkeypatch.setenv("AGENT_INFRA_LOGS", str(tmp_path / "l"))
    assert ops_main(["measure"]) == 1
    db = layout().hub_db
    db.parent.mkdir(parents=True)
    db.write_bytes(b"no database " * 1000)
    monkeypatch.setattr(measure.health, "rss_mb", lambda: {"hub+brain": 361.4})
    line = measure.take(layout(), datetime.now(UTC), asker=lambda url, token: (200, 5.0))
    assert line["delivery_s"] is None and line["refusals"] is None and line["tables_mb"] is None
    assert line["slow_database"] is None and line["hub_start_s"] is None
    assert (
        line["stood_still"] is None and len(line["failed"]) == 7
    )  # each number read from the database, and no other
    assert line["memory_mb"] == {"hub+brain": 361} and line["answers_ms"]["ready"] == 5.0
    measure.keep(measure.path(layout()), line)
    assert ops_main(["measure", "--show", "3"]) == 0
    said = capsys.readouterr().out
    assert line["day"] in said and "refused not known" in said


def test_memory_is_counted_for_each_service_and_not_for_the_shells_above_it():
    def proc(mb, cmd):
        return health.Proc(1, 1, mb, cmd)

    got = measure.memory_each(
        [
            proc(12, "uv run python -m hub.serve --host 127.0.0.1 --port 8700"),
            proc(10, "/x/python -I -S /x/ops/supervise.py -- python -m hub.serve --port 8700"),
            proc(89, "/x/python -m hub.serve --host 127.0.0.1 --port 8700"),
            proc(70, "/x/python -m hub.serve --host 127.0.0.1 --port 18700"),  # a drill's copy
            proc(23, "/x/python /x/uvicorn --factory brain.mcp.__main__:build --port 8710"),
            proc(36, "/x/python -m brain run"),
            proc(36, "/x/python -m hub_teams supervise"),
            proc(9, "/x/python -m hub_teams.resources"),
            proc(15, "/x/python -m hub_node"),
            proc(2, "java -Dapp.name=neo4j"),
            proc(54, "java -cp /opt/neo4j/lib/* Main"),
        ]
    )
    assert got == {
        "hub": 89, "brain-mcp": 23, "brain-indexer": 36, "team-supervisor": 36, "hub-node": 15, "neo4j": 56,
    }  # fmt: skip
    assert measure.memory_each([]) is None


def test_the_supervisors_turns_of_one_day(tmp_path):
    def line(ts, ms, event="pass"):
        return json.dumps({"ts": ts, "event": event, "ms": ms})

    (tmp_path / "supervisor.log.1").write_text(line("2026-12-31T00:00:01", 400) + "\n")
    (tmp_path / "supervisor.log").write_text(
        "\n".join(
            [
                line("2026-12-31T12:00:00", 600),
                line("2026-12-31T23:59:59", 2500),
                line("2027-01-01T00:00:05", 9000),  # the next day
                line("2026-12-31T13:00:00", 7, "team"),
                'half a line "pass" 2026-12-31',
            ]
        )
    )
    got = measure.supervisor_turns(tmp_path, "2026-12-31")
    assert got == {"n": 3, "half": 600.0, "nine_of_ten": 2500.0, "longest": 2500.0, "over_2s": 1}
    assert measure.supervisor_turns(tmp_path, "2026-12-29") is None
    assert measure.supervisor_turns(tmp_path / "none", "2026-12-31") is None


@pytest.mark.asyncio
async def test_database_work_over_a_second_is_counted_with_its_place(hub, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(conn, "SLOW_S", 0.05)
    # a clock of its own: only a hold below moves it, so a slow machine cannot add a slow piece of work of somebody else's
    clock = [0.0]
    monkeypatch.setattr(conn, "monotonic", lambda: clock[0])
    # and a database of its own: on the hub's, its own background writer can queue behind a hold and be counted
    db = await conn.Database.open(str(tmp_path / "counted.db"))

    async def hold() -> None:
        async with db.write():
            await asyncio.sleep(0.01)  # the other one is asking for the lock by now
            clock[0] += 0.15

    await asyncio.gather(hold(), hold())  # the second one waits for the first
    assert db.slow.n == 3  # two held, one waited
    first = db.slow.taken(None, "2026-12-31")
    got = json.loads(first)["2026-12-31"]
    assert got["n"] == 3 and got["longest_ms"] >= 140
    assert all(
        s.startswith(("write held ", "write waited ")) and "(hold)" in s for s in got["sites"]
    )
    assert db.slow.n == 0
    assert json.loads(db.slow.taken(first, "2026-12-31"))["2026-12-31"] == got
    assert json.loads(db.slow.taken("damaged", "x")) == {
        "x": {"n": 0, "longest_ms": 0, "sites": {}}
    }
    await db.close()
    task = asyncio.create_task(alive._database(hub.db, 0.01))
    today = timefmt.ymd(datetime.now(UTC).isoformat())
    stored = None
    async with asyncio.timeout(20):  # until it has written, however busy the machine is
        while stored is None:
            await asyncio.sleep(0.02)
            stored = measure.slow_database(_open(hub), today)
    task.cancel()
    assert stored is not None and stored["n"] >= 0


@pytest.mark.asyncio
async def test_a_start_is_timed_from_the_supervisors_note(hub, tmp_path):  # noqa: F811
    db_path = str(tmp_path / "data" / "hub" / "hub.db")
    (tmp_path / "data" / "run").mkdir(parents=True)
    now = time.time()
    assert await alive.note_start(hub.db, db_path, now) is None  # no note: started by hand
    starts = tmp_path / "data" / "run" / "hub.starts"
    starts.write_text(json.dumps([{"at": now - 7200}]))
    assert await alive.note_start(hub.db, db_path, now) is None  # an old note is not this start
    for ago in (4.0, 9.5, 2.0):
        starts.write_text(json.dumps([{"at": now - ago}]))
        assert await alive.note_start(hub.db, db_path, now) == pytest.approx(ago, abs=0.01)
    assert await alive.note_start(hub.db, str(tmp_path / "other.db"), now) is None
    today = timefmt.ymd(datetime.fromtimestamp(now, UTC).isoformat())
    assert measure.hub_start(_open(hub), today) == {"n": 3, "longest_s": 9.5}
