"""The Now card: what is true about Ayman today, in at most 1200 characters, built by a script from the facts table (no model).

An agent gets it with its first reply and again only when it changed, so an old memory of the agent's own cannot win. Only the
status of ventures, projects and jobs, his home and a current trip can be on it (`card_facts`); a claim, a scheduled or a past
fact, money, identity or anything about another person cannot. A build that is too long is refused and the last card stays."""

from __future__ import annotations

import hashlib
import json
import logging
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

import aiosqlite

from hub.db.conn import Database
from hub.facts.words import ENDED, LIVE, PAUSED, key, status_of
from hub.invisible import is_invisible

log = logging.getLogger("hub.facts")
MAX_CHARS = 1200
SPEAKERS_KEY = "facts_speakers"

# reads through the database (waits for a writer) or, inside a write block, through its connection
Rows = Callable[..., Awaitable[Sequence[aiosqlite.Row]]]


class TooLong(ValueError):
    def __init__(self, length: int) -> None:
        super().__init__(f"the card has {length} characters, {MAX_CHARS} are allowed")
        self.length = length


@dataclass(frozen=True)
class Card:
    text: str
    hash: str  # of everything but the date line: a new day alone is no reason to send it again


@dataclass(frozen=True)
class CardFact:
    subject: str
    attribute: str  # status | home | location
    value: str
    since: datetime
    until: datetime | None
    unconfirmed_since: datetime | None
    also: tuple[str, ...]  # its other names
    source: str
    said_at: datetime


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def year_ago(at: datetime) -> datetime:
    """The same day twelve months earlier (29 Feb -> 28 Feb)."""
    try:
        return at.replace(year=at.year - 1)
    except ValueError:
        return at.replace(year=at.year - 1, day=28)


def clean(text: str) -> str:
    """One line with nothing hidden in it: a stored value can never add a line or turn the text around."""
    out = []
    for ch in text:
        if unicodedata.category(ch) in ("Cc", "Zl", "Zp"):
            out.append(" ")
        elif not is_invisible(ch):
            out.append(ch)
    return " ".join("".join(out).split())


def _part(text: str) -> str:
    return clean(text).replace("|", "/")  # "|" separates the card's own parts


def day(at: datetime, tz: tzinfo) -> str:
    local = at.astimezone(tz)
    return f"{local.day} {local:%b %Y}"


def rows_of(c: aiosqlite.Connection) -> Rows:
    async def rows(sql: str, params: Any = ()) -> list[aiosqlite.Row]:
        async with c.execute(sql, params) as cur:
            return list(await cur.fetchall())

    return rows


async def card_facts(db: Database, now: datetime) -> list[CardFact]:
    """The facts the card may show; also all that a reader with little trust may see."""
    return await _facts(db.fetchall, now)


def as_json(f: CardFact) -> dict[str, Any]:
    return {k: iso(v) if isinstance(v, datetime) else v for k, v in asdict(f).items()}


async def _facts(rows: Rows, now: datetime) -> list[CardFact]:
    aliases: dict[str, list[str]] = {}
    for a in await rows("SELECT subject_id, label FROM fact_aliases ORDER BY label"):
        aliases.setdefault(a["subject_id"], []).append(a["label"])
    out = []
    # a status only of a venture, project or job: the status of a person could be about their health
    for r in await rows(
        "SELECT f.*, s.name FROM facts f JOIN fact_subjects s ON s.id=f.subject_id"
        " WHERE f.state='current' AND (f.valid_from IS NULL OR f.valid_from <= :now)"
        " AND (f.valid_to IS NULL OR f.valid_to > :now) AND ("
        " (f.attribute='status' AND f.category IN ('venture','job','temporary')"
        "  AND (s.kind IN ('venture','project') OR (s.kind='other' AND f.category='job')))"
        " OR (s.kind='self' AND f.attribute='home' AND f.category='home')"
        " OR (s.kind='self' AND f.attribute='location' AND f.category='temporary'))"
        " ORDER BY f.attribute, s.name COLLATE NOCASE, s.id",
        {"now": iso(now)},
    ):
        value = r["value"]
        if r["attribute"] == "status":
            value = status_of(value)
            if value is None:
                continue  # not one of the three states: there is no line for it
        since = parse(r["valid_from"] or r["said_at"])
        if value == ENDED and since < year_ago(now):
            continue
        # by its own date, so the card is right even if the nightly run has not marked it yet
        due = r["unconfirmed_since"] or r["check_by"]
        out.append(
            CardFact(
                subject=r["name"],
                attribute=r["attribute"],
                value=value,
                since=since,
                until=parse(r["valid_to"]) if r["valid_to"] else None,
                unconfirmed_since=parse(due) if due and parse(due) <= now else None,
                also=tuple(n for n in aliases.get(r["subject_id"], []) if key(n) != key(r["name"])),
                source=r["source"],
                said_at=parse(r["said_at"]),
            )
        )
    return out


def last_day(until: datetime, tz: tzinfo) -> str:
    """The last day it holds: a trip that ends at midnight is over the day before."""
    return day(until - timedelta(microseconds=1), tz)


async def speakers(rows: Rows) -> list[str]:
    """The agents that may pass on his words. hub/trust writes the list; a broken one lets nobody speak."""
    found = await rows("SELECT value FROM hub_state WHERE key=?", (SPEAKERS_KEY,))
    try:
        ids = json.loads(found[0]["value"]) if found else []
    except ValueError:
        ids = []
    return [x for x in ids if isinstance(x, str)] if isinstance(ids, list) else []


async def build(db: Database, now: datetime, tz: tzinfo) -> Card:
    return await _build(db.fetchall, now, tz)


async def _build(rows: Rows, now: datetime, tz: tzinfo) -> Card:
    facts = await _facts(rows, now)

    def open_since(f: CardFact) -> str:
        at = f.unconfirmed_since
        return f" (unconfirmed since {day(at, tz)})" if at else ""

    def named(f: CardFact) -> str:
        nicks = ", ".join(f'"{_part(n)}"' for n in f.also)
        return _part(f.subject) + (f", also {nicks}" if nicks else "")

    status = [f for f in facts if f.attribute == "status"]
    live = [_part(f.subject) + open_since(f) for f in status if f.value == LIVE]
    paused = [
        f"{_part(f.subject)} (since {day(f.since, tz)}){open_since(f)}"
        for f in status
        if f.value == PAUSED
    ]
    ended = [
        f"{named(f)} ({f.since.astimezone(tz):%b %Y}){open_since(f)}"
        for f in status
        if f.value == ENDED
    ]
    place = [f"PLACE: {_part(f.value)}{open_since(f)}" for f in facts if f.attribute == "home"]
    trips = [
        f"TRAVEL: {_part(f.value)}{f' until {last_day(f.until, tz)}' if f.until else ''}{open_since(f)}"
        for f in facts
        if f.attribute == "location"
    ]
    speaking = ", ".join(map(_part, await speakers(rows))) or "nobody yet"
    lines = [
        *(f"{label}: {' | '.join(x)}" for label, x in
          (("LIVE", live), ("PAUSED", paused), ("ENDED", ended)) if x),
        " | ".join(place + (trips or ["TRAVEL: none recorded"])),
        f"SPEAKS FOR AYMAN: {speaking}",
        "PINGS: don't message Ayman first about mail, calendar or flights. Report it to the hub.",
        "LEARNED SOMETHING? Save it with Ayman's exact words.",
        "Not listed means unknown. Ask, don't assume.",
    ]  # fmt: skip
    body = "\n".join(lines)
    text = f"NOW {day(now, tz)}. Facts about Ayman. If your memory differs, use this.\n{body}"
    if len(text) > MAX_CHARS:
        raise TooLong(len(text))
    return Card(text, hashlib.sha256(body.encode()).hexdigest())


async def store(db: Database, card: Card, now: datetime) -> None:
    async with db.write() as c:
        await _store(c, card, now)


async def _store(c: aiosqlite.Connection, card: Card, now: datetime) -> None:
    await c.execute(
        "INSERT INTO fact_cards(id, text, hash, built_at) VALUES (1,?,?,?) ON CONFLICT(id) DO UPDATE"
        " SET text=excluded.text, hash=excluded.hash, built_at=excluded.built_at",
        (card.text, card.hash, iso(now)),
    )


async def rebuild(c: aiosqlite.Connection, now: datetime, tz: tzinfo) -> Card:
    """Build and store in the caller's transaction, so nothing forgotten in between can come back. May raise TooLong."""
    card = await _build(rows_of(c), now, tz)
    await _store(c, card, now)
    return card


async def refresh(c: aiosqlite.Connection, now: datetime, tz: tzinfo) -> None:
    """After a change, in its transaction. The stored card stays when it says the same (its date moves with the nightly run)
    and when the new one is too long."""
    try:
        card = await _build(rows_of(c), now, tz)
    except TooLong as e:
        log.error("the Now card was refused: %d characters", e.length)
        return
    old = await rows_of(c)("SELECT hash FROM fact_cards")
    if not old or old[0]["hash"] != card.hash:
        await _store(c, card, now)


async def serve(db: Database, session_key: str, now: datetime) -> str | None:
    """The stored card, once per session and again when it changed. Never built here: a read must stay cheap."""
    new = await db.fetchone(
        "SELECT 1 FROM fact_cards k WHERE NOT EXISTS"
        " (SELECT 1 FROM fact_card_sent s WHERE s.session_key=? AND s.hash=k.hash)",
        (session_key,),
    )
    if new is None:
        return None
    async with db.write() as c:
        # two calls of one session at once: only the one that changes the row gets the text
        done = await c.execute(
            "INSERT INTO fact_card_sent(session_key, hash, at) SELECT ?, hash, ? FROM fact_cards WHERE true"
            " ON CONFLICT(session_key) DO UPDATE SET hash=excluded.hash, at=excluded.at"
            " WHERE fact_card_sent.hash != excluded.hash",
            (session_key, iso(now)),
        )
        if done.rowcount != 1:
            return None
        return (await rows_of(c)("SELECT text FROM fact_cards"))[0]["text"]


_SAID = {"owner": "said by Ayman", "relay": "Ayman's words, passed on", "system": "from the system that records it",
         "signed": "from a signed paper", "note": "from his own note"}  # fmt: skip


async def note_text(db: Database, now: datetime, tz: tzinfo = UTC) -> str:
    """The same facts as a note for the librarian to file: every line with its source and date. Text only, nothing is written."""
    lines = []
    for f in await card_facts(db, now):
        what = {"home": "Home", "location": "Away at"}.get(f.attribute, clean(f.subject))
        also = (
            f" (also {', '.join(map(clean, f.also))})" if f.also and f.attribute == "status" else ""
        )
        until = f", until {last_day(f.until, tz)}" if f.until else ""
        doubt = f"; unconfirmed since {day(f.unconfirmed_since, tz)}" if f.unconfirmed_since else ""
        source = _SAID.get(f.source, f.source)
        lines.append(
            f"- {what}{also}: {clean(f.value)}{until} ({source}, as of {day(f.said_at, tz)}{doubt})"
        )
    today = day(now, tz)
    head = [
        "---",
        "type: concept",
        "title: Ayman now",
        "tags: [facts]",
        f"summary: What is true about Ayman as of {today}, written by the hub from its facts table.",
        "status: active",
        f"created: {now.astimezone(tz):%Y-%m-%d}",
        "---",
        "",
        "# Ayman now",
        "",
        f"As of {today}. The hub owns these facts; correct them there, not here.",
        "",
    ]
    return "\n".join([*head, *(lines or ["Nothing recorded."])]) + "\n"
