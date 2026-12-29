"""Once a night, by script: what ended goes to history, what starts becomes current, what is old is asked about, folded or
dropped, and the Now card is built again. Running it twice changes nothing the second time.

Every step is a rule about dates, so a night that was missed is caught up by the next one."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, tzinfo
from typing import Any

import aiosqlite

from hub.db.conn import Database
from hub.db.util import new_id
from hub.facts.card import TooLong, clean, iso, parse, rebuild, rows_of, year_ago
from hub.facts.rules import RANK, Kind, Source, same

log = logging.getLogger("hub.facts")

CLAIM_KEEP = timedelta(days=30)
CHANGE_KEEP = timedelta(days=60)
QUESTION_KEEP = timedelta(days=60)
SENT_KEEP = timedelta(days=7)
MAX_YEAR_LINE = 300

Purge = Callable[[aiosqlite.Connection, datetime], Awaitable[int]]  # hub/items/store.purge


@dataclass
class Counts:
    ended: int = 0  # current facts past their end
    started: int = 0  # scheduled facts that became current
    set_aside: int = 0  # scheduled facts that something newer had replaced, or that ended before they were started
    unconfirmed: int = 0
    questions: int = 0
    claims: int = 0
    items: int | None = None  # None = no purge was passed in, or it failed
    folded: int = 0  # history rows
    changes: int = 0
    closed_questions: int = 0
    sent: int = 0
    card_chars: int = 0
    too_long: bool = False  # the card was refused at card_chars characters; the last one stays


async def run(db: Database, now: datetime, tz: tzinfo, purge: Purge | None = None) -> Counts:
    n = Counts()
    async with db.write() as c:
        await _end(c, now, n)
        await _start(c, now, n)
        await _ask(c, now, n)
        n.claims = await _drop(c, "facts WHERE state='claim' AND created_at < ?", now - CLAIM_KEEP)
    if purge is not None:
        try:  # its own transaction: a fault of the board must not leave agents with yesterday's card
            async with db.write() as c:
                n.items = await purge(c, now)
        except Exception:
            log.exception("nightly purge of items failed")
    async with db.write() as c:
        await _fold(c, now, tz, n)
        n.changes = await _drop(c, "fact_changes WHERE at < ?", now - CHANGE_KEEP)
        n.closed_questions = await _drop(
            c, "fact_questions WHERE closed_at < ?", now - QUESTION_KEEP
        )
        n.sent = await _drop(c, "fact_card_sent WHERE at < ?", now - SENT_KEEP)
        try:
            n.card_chars = len((await rebuild(c, now, tz)).text)
        except TooLong as e:
            n.card_chars, n.too_long = e.length, True
            log.error("the Now card was refused: %d characters", e.length)
    return n


async def _drop(c: aiosqlite.Connection, what: str, before: datetime) -> int:
    return (await c.execute(f"DELETE FROM {what}", (iso(before),))).rowcount


async def _to_history(c: aiosqlite.Connection, fact: Any, ended_at: str, why: str, at: str) -> None:
    await c.execute(
        "INSERT INTO fact_history(id, subject_id, attribute, value, category, kind, source, quote, said_by, message_id,"
        " said_at, valid_from, valid_to, ended_at, why, created_at)"
        " SELECT ?, subject_id, attribute, value, category, kind, source, quote, said_by, message_id,"
        " said_at, valid_from, valid_to, ?, ?, ? FROM facts WHERE id=?",
        (new_id(), ended_at, why, at, fact["id"]),
    )
    await c.execute("DELETE FROM facts WHERE id=?", (fact["id"],))


async def _changed(c: aiosqlite.Connection, fact: Any, before: Any, after: Any, at: str) -> None:
    await c.execute(
        "INSERT INTO fact_changes(id, subject_id, attribute, before, after, at) VALUES (?,?,?,?,?,?)",
        (
            new_id(),
            fact["subject_id"],
            fact["attribute"],
            json.dumps(dict(before)) if before else None,
            json.dumps(dict(after)) if after else None,
            at,
        ),
    )


async def _end(c: aiosqlite.Connection, now: datetime, n: Counts) -> None:
    at = iso(now)
    for f in await rows_of(c)(
        "SELECT * FROM facts WHERE state='current' AND valid_to <= ? ORDER BY id", (at,)
    ):
        await _to_history(c, f, f["valid_to"], "ended", at)
        await _changed(c, f, f, None, at)
        n.ended += 1


def _rank(fact: Any) -> int:
    return RANK[Kind(fact["kind"])][Source(fact["source"])]


async def _start(c: aiosqlite.Connection, now: datetime, n: Counts) -> None:
    """In the order they start, so two that became due while the hub was off end as they would have one by one."""
    at, rows = iso(now), rows_of(c)
    for f in await rows(
        "SELECT * FROM facts WHERE state='scheduled' AND valid_from <= ? ORDER BY valid_from, said_at, id",
        (at,),
    ):
        if f["valid_to"] and f["valid_to"] <= at:
            await _to_history(c, f, f["valid_to"], "ended", at)
            n.set_aside += 1
            continue
        found = await rows(
            "SELECT * FROM facts WHERE state='current' AND subject_id=? AND attribute=?",
            (f["subject_id"], f["attribute"]),
        )
        current = found[0] if found else None
        # something said later wins, and a note never replaces his own word just because it had a start date
        if current and (current["said_at"] > f["said_at"] or _rank(current) > _rank(f)):
            await _to_history(c, f, at, "late", at)
            n.set_aside += 1
            continue
        if current:
            await _to_history(c, current, f["valid_from"], "replaced", at)
        await c.execute("UPDATE facts SET state='current' WHERE id=?", (f["id"],))
        await _changed(c, f, current, {**dict(f), "state": "current"}, at)
        n.started += 1


async def _ask(c: aiosqlite.Connection, now: datetime, n: Counts) -> None:
    at = iso(now)
    marked = await c.execute(
        "UPDATE facts SET unconfirmed_since=check_by"
        " WHERE state='current' AND check_by <= ? AND unconfirmed_since IS NULL",
        (at,),
    )
    n.unconfirmed = marked.rowcount
    for f in await rows_of(c)(
        "SELECT * FROM facts WHERE state='current' AND check_by <= ? ORDER BY check_by, id", (at,)
    ):
        opened = await c.execute(
            "INSERT INTO fact_questions(id, topic, why, subject_id, fact_id, created_at) VALUES (?,?,'check',?,?,?)"
            " ON CONFLICT DO NOTHING",  # one open question per topic
            (
                new_id(),
                f"check:{f['subject_id']}:{f['attribute']}",
                f["subject_id"],
                f["id"],
                at,
            ),
        )
        n.questions += opened.rowcount


# ---- history older than twelve months: one line a year per subject
def _chains(line: str) -> dict[str, list[str]]:
    """attribute -> its values in order, read back from a line this module wrote."""
    out: dict[str, list[str]] = {}
    for part in line.partition(": ")[2].split("; "):
        attribute, _, values = part.partition(" ")
        if values:
            out[attribute] = values.split(" -> ")
    return out


def _value(text: str) -> str:
    return clean(text).replace(";", ",").replace("->", "-")  # the line's own separators


def _line(year: int, chains: dict[str, list[str]]) -> str:
    line = f"{year}: " + "; ".join(f"{a} {' -> '.join(v)}" for a, v in chains.items())
    return line if len(line) <= MAX_YEAR_LINE else line[: MAX_YEAR_LINE - 1] + "…"


async def _fold(c: aiosqlite.Connection, now: datetime, tz: tzinfo, n: Counts) -> None:
    rows, cut = rows_of(c), iso(year_ago(now))
    years: dict[tuple[str, int], dict[str, list[str]]] = {}
    # in the order things were said: a late import then stands where it belongs
    for h in await rows(
        "SELECT * FROM fact_history WHERE ended_at < ? ORDER BY said_at, id", (cut,)
    ):
        n.folded += 1
        if h["why"] == "undone":
            continue  # it was never true
        at = (h["subject_id"], parse(h["ended_at"]).astimezone(tz).year)
        if at not in years:
            old = await rows("SELECT line FROM fact_years WHERE subject_id=? AND year=?", at)
            years[at] = _chains(old[0]["line"]) if old else {}
        chain = years[at].setdefault(h["attribute"], [])
        if not chain or not same(chain[-1], _value(h["value"])):
            chain.append(_value(h["value"]))
    for (subject, year), chains in years.items():
        await c.execute(
            "INSERT INTO fact_years(subject_id, year, line) VALUES (?,?,?)"
            " ON CONFLICT(subject_id, year) DO UPDATE SET line=excluded.line",
            (subject, year, _line(year, chains)),
        )
    await _drop(c, "fact_history WHERE ended_at < ?", year_ago(now))
