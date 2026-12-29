"""Random mornings: the board ends the same whether everything is seen once, seen again and again, or found after an outage."""

from __future__ import annotations

import copy
import json
import random
import shutil
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path

import pytest

from hub.db import migrate
from hub.db.conn import Database
from hub.items import store
from tests.collectors.conftest import (
    AIRLINE,
    FRIEND,
    STRANGER,
    World,
    event,
    local,
    mail,
    make_world,
)

STREAMS, PER_TEST = 200, 20
Act = Callable[[World], None]


def _mail(*args, **kw) -> Act:
    return lambda w: void(w.google.deliver(mail(*args, **kw)))


def void(_: object) -> None: ...


def _add(e: dict) -> Act:
    return lambda w: w.events.append(copy.deepcopy(e))


def _edit(event_id: str, **change) -> Act:
    def act(w: World) -> None:
        for e in w.events:
            if e["id"] == event_id:
                e.update(copy.deepcopy(change), updated=store.iso(w.now))

    return act


def _remove(event_id: str) -> Act:
    return lambda w: void(
        w.events.__setitem__(slice(None), [e for e in w.events if e["id"] != event_id])
    )


def stream(rng: random.Random) -> list[Act]:
    """15 things that happen, one every ten minutes from 8:00 on. Flights leave in the evening."""
    acts: list[Act] = []
    ids: list[str] = []
    for i in range(15):
        what = rng.randrange(12)
        number, gate = rng.choice(["AB1234", "CD55"]), rng.choice(["C40", "C42", "B7"])
        clock = f"{rng.randrange(6, 9)}:{rng.randrange(10, 59)} PM"
        if what == 0:
            acts.append(_mail(f"Flight {number} on Feb 10: gate {gate}"))
        elif what == 1:
            acts.append(
                _mail("Your trip has changed", body=f"Flight {number} Feb 10. New gate {gate}.")
            )
        elif what == 2:
            acts.append(_mail(f"Flight {number} on Feb 10 is delayed to {clock}"))
        elif what == 3:
            acts.append(_mail(rng.choice(["Your itinerary", "Hotel booking confirmed"])))
        elif what == 4:
            acts.append(
                _mail(
                    rng.choice(["Hello", "Your password", "[HUB] x"]),
                    rng.choice([FRIEND, STRANGER]),
                )
            )
        elif what == 5:
            acts.append(_mail("News", STRANGER, List_Id="<x>"))
        elif what == 6 and f"f{number}" not in ids:
            ids.append(f"f{number}")
            title = f"Flight to Dallas ({number})"
            trip = event(ids[-1], local(19), title, eventType="fromGmail")
            acts.append(lambda w, e=trip: _add({**e, "updated": store.iso(w.now)})(w))
        elif what in (7, 8) or not (mine := [e for e in ids if e[0] == "e"]):
            ids.append(f"e{i}")
            acts.append(
                _add(event(ids[-1], local(rng.randrange(15, 22), rng.randrange(60)), f"call {i}"))
            )
        elif what == 9:
            acts.append(_remove(rng.choice(mine)))
        elif what == 10:
            start = event("x", local(rng.randrange(15, 22), day=rng.choice([10, 11])))
            acts.append(_edit(rng.choice(mine), start=start["start"], end=start["end"]))
        else:
            answer = rng.choice(["accepted", "declined"])
            guest = {"email": AIRLINE, "self": True, "responseStatus": answer}
            acts.append(_edit(rng.choice(mine), attendees=[guest]))
    return acts


async def board(w: World) -> tuple[list, int]:
    """What is still open, without its row ids, its history and the times of the sightings."""
    out = []
    for i in await w.db.fetchall("SELECT * FROM items WHERE state='open' AND kind != 'system'"):
        detail = {
            k: v
            for k, v in json.loads(i["detail"]).items()
            if v is not None and k not in ("as_of", "mail_at", "gone")
        }
        known = await w.db.fetchall(
            "SELECT source, outside_id FROM item_aliases WHERE item_id=? AND source != 'ical'",
            (i["id"],),
        )
        fields = [i[k] for k in ("kind", "severity", "title", "start_at", "end_at", "place")]
        out.append((repr(fields), sorted(detail.items()), sorted(map(tuple, known))))
    return sorted(out, key=repr), await w.counted()


async def play(db: Database, acts: list[Act], how: str, rng: random.Random) -> tuple[list, int]:
    w = make_world(db, local(8, 1), open_matched_mail=True)
    await w.set("collect_named_people", ["bluekite.example", "harborair.example"])
    await w.turn()
    off = range(0)
    if how == "outage":
        first = rng.randrange(len(acts))
        off = range(first, rng.randrange(first, len(acts)) + 1)
    for n, act in enumerate(acts):
        w.now += timedelta(minutes=10)
        w.google.now = w.now
        act(w)
        if n in off:
            w.google.oldest_history = (
                w.google.history_id + 1
            )  # by the time it is back, the cursor is lost
            continue
        await w.turn()
        if how == "twice":
            async with db.write() as c:
                await c.execute("UPDATE collectors SET cursor='1000' WHERE name='mail'")
            w.now += timedelta(minutes=1)
            await w.turn()
            w.now -= timedelta(minutes=1)
    w.now += timedelta(minutes=10)
    await w.turn()
    return await board(w)


async def empty_hub(path: Path) -> Path:
    """Migrated once, then copied: 900 databases are needed."""
    db = await Database.open(str(path))
    await migrate.migrate(db)
    await migrate.seed(db)
    await db.close()  # the last connection: everything is in the one file
    return path


@pytest.mark.parametrize("block", range(STREAMS // PER_TEST))
async def test_same_board_once_twice_or_after_an_outage(tmp_path, block):
    empty = await empty_hub(tmp_path / "empty.db")
    seen_items = 0
    for seed in range(block * PER_TEST, (block + 1) * PER_TEST):
        acts = stream(random.Random(seed))
        ends = {}
        for how in ("once", "twice", "outage"):
            path = tmp_path / f"{seed}-{how}.db"
            shutil.copy(empty, path)
            db = await Database.open(str(path))
            await db.conn.execute("PRAGMA synchronous=OFF")
            ends[how] = await play(db, acts, how, random.Random(seed))
            await db.close()
            path.unlink()
        assert ends["once"] == ends["twice"], f"seed {seed}"
        assert ends["once"] == ends["outage"], f"seed {seed}"
        seen_items += len(ends["once"][0])
    assert seen_items > PER_TEST  # the streams are not empty
