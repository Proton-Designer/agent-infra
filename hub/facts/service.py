"""What he says is saved where he says it, and only what he really said (Brain + Board, revised). Tables: migration 071.

The hub decides whose word a statement is, never the caller (`_remember`): his own session, a message of his that holds the
quote, an agent on the speakers list, or nobody who may set a fact. hub/facts/rules.py then decides what the statement does,
and `save` applies that in the caller's one write transaction, so two agents at once cannot both win.

Mode: hub_state `facts_mode` (off|shadow|on) overrides the setting. off: 404. shadow: `remember` does everything and is then
rolled back, only the number of each result stays (hub_state `facts_shadow`). Audit rows hold ids and counts, never text."""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import aiosqlite

from brain import write_guard
from hub.auth.deps import AuthContext
from hub.console import timefmt
from hub.db.audit import audit
from hub.db.conn import Database
from hub.db.util import new_id
from hub.facts import card, dates, words
from hub.facts.rules import (
    PROTECTED,
    Action,
    Category,
    Kind,
    Mode,
    Source,
    Statement,
    check_by,
    decide,
    needs_owner,
    over,
    same,
)
from hub.rooms.errors import HubError
from hub.trust import service as trust

OWNER = "ayman"
MODES = ("off", "shadow", "on")
MODE_KEY, SHADOW_KEY = "facts_mode", "facts_shadow"
ORIGINS = ("his_words", "system", "signed", "note", "guess", "outside")
SUBJECT_KINDS = ("venture", "person", "place", "project", "other")
HAS_STATUS = ("venture", "project")
INSIDE = ("owner", "local")  # the tiers that may read facts and pass on his words
NOT_A_STATUS = (
    "a status is live, paused or ended"  # said only of a venture or project that is known
)
SHADOW = "shadow mode: nothing was saved"
# what the card shows of him, whatever an agent files it under: a trip always ends, and no system overrules him on either
OF_HIM = {"home": Category.HOME, "location": Category.TEMPORARY}
MAX_VALUE, MAX_QUOTE, MAX_NAME, MAX_VIEW = 300, 500, 80, 1500
ATTRIBUTE = re.compile(r"[a-z][a-z0-9_]{0,39}")
_SSN = re.compile(r"(?<!\d)\d{3}[- ]\d{2}[- ]\d{4}(?!\d)|\b(?:ssn|social security)\D{0,20}\d{9}(?!\d)", re.I)  # fmt: skip
# a password, a PIN, a door code, a passport or account number: the word for it, then something with digits in it
_LABELLED = re.compile(
    r"\b(?:(?:password|passcode|passwd|pwd|pin|cvv|cvc|otp|code)(?:\s+(?:is|was|number|for\s+\w+)|\s*[:=])*\s+(?=\S*\d)\S{3,}|"
    r"(?:passport|licen[cs]e|visa|routing|account|acct|iban|tax id|itin|ein)(?:\s+(?:is|number|no\.?|id)|\s*[:=#])*\s+(?=(?:\S*\d){6})\S+)",
    re.I,
)
_DIGITS = re.compile(r"\d+(?:[ .–-]\d+)*")
_COLS = (
    "subject_id, attribute, value, category, kind, source, quote, said_by, message_id, said_at,"
    " valid_from, valid_to"
)


@dataclass(frozen=True)
class Config:
    mode: str = "off"
    tz: str = "UTC"  # what "until 3 March" means in an answer (HUB_WAKE_TIMEZONE)
    # hub/trust: the message holds words from outside, so it is never his
    is_outside: Callable[[aiosqlite.Connection, str], Awaitable[bool]] = trust.is_outside


@dataclass(frozen=True)
class Remember:
    subject: str
    attribute: str
    value: str
    category: Category = Category.OTHER
    kind: Kind = Kind.DECLARED
    quote: str = ""
    message_id: str | None = None
    origin: str = "guess"
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    new_subject_kind: str | None = None


@dataclass(frozen=True)
class Outcome:
    result: str  # saved|confirmed|history|scheduled|claim|ignored|asked|recheck|refused
    why: str
    fact_id: str | None = None
    question_id: str | None = None


@dataclass(frozen=True)
class Draft:
    """A statement whose source the hub has settled. `subject_id` None = the name is not known (yet)."""

    subject_id: str | None
    attribute: str
    value: str
    category: Category
    kind: Kind
    source: Source
    quote: str
    said_by: str
    message_id: str | None
    said_at: datetime
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    name: str = ""  # the subject as it was called
    id: str = ""  # a scheduled fact keeps its id when it starts

    def statement(self) -> Statement:
        return Statement(
            self.kind, self.source, self.value, self.said_at, self.category, self.valid_from, self.valid_to,
            Mode.STATES, self.subject_id is not None,
        )  # fmt: skip

    def cols(self) -> tuple[Any, ...]:
        return (
            self.subject_id, self.attribute, self.value, self.category.value, self.kind.value, self.source.value,
            self.quote, self.said_by, self.message_id, iso(self.said_at), _iso_or(self.valid_from),
            _iso_or(self.valid_to),
        )  # fmt: skip


def iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso_or(at: datetime | None) -> str | None:
    return iso(at) if at else None


def _t(ts: str | None) -> datetime | None:
    return datetime.fromisoformat(ts) if ts else None


def _draft(row: Any, name: str = "") -> Draft:
    """From a facts row, or from the statement a question keeps. Without its id: it is a statement, not that row."""
    said = _t(row["said_at"])
    assert said is not None
    return Draft(
        row["subject_id"], row["attribute"], row["value"], Category(row["category"]), Kind(row["kind"]),
        Source(row["source"]), row["quote"], row["said_by"], row["message_id"], said, _t(row["valid_from"]),
        _t(row["valid_to"]), name,
    )  # fmt: skip


is_owner = (
    trust.is_owner
)  # his own session or token: never a persona or an agent, whatever scopes it holds


def _only_owner(ctx: AuthContext) -> None:
    if not is_owner(ctx):
        raise HubError(403, "only ayman can do this")


def only_admin(ctx: AuthContext) -> None:
    if not is_owner(ctx) and "admin" not in ctx.scopes:
        raise HubError(403, "only ayman or an admin can do this")


async def _all(c: aiosqlite.Connection, sql: str, params: tuple = ()) -> list[Any]:
    async with c.execute(sql, params) as cur:
        return list(await cur.fetchall())


async def _one(c: aiosqlite.Connection, sql: str, params: tuple = ()) -> Any:
    async with c.execute(sql, params) as cur:
        return await cur.fetchone()


@asynccontextmanager
async def attempt(c: aiosqlite.Connection, keep: bool = True) -> AsyncIterator[None]:
    """A part of a write transaction that is undone on an error, or on purpose (`keep` False: shadow)."""
    await c.execute("SAVEPOINT facts")
    try:
        yield
    except Exception:
        await c.execute("ROLLBACK TO facts")
        await c.execute("RELEASE facts")
        raise
    if not keep:
        await c.execute("ROLLBACK TO facts")
    await c.execute("RELEASE facts")


# ---- settings in hub_state
async def get_state(c: aiosqlite.Connection, key: str) -> str | None:
    row = await _one(c, "SELECT value FROM hub_state WHERE key=?", (key,))
    return row["value"] if row else None


async def put_state(c: aiosqlite.Connection, key: str, value: str, now: datetime) -> None:
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'facts')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at,"
        " updated_by=excluded.updated_by",
        (key, value, iso(now)),
    )


async def mode(db: Database, cfg: Config) -> str:
    row = await db.fetchone("SELECT value FROM hub_state WHERE key=?", (MODE_KEY,))
    return row["value"] if row and row["value"] in MODES else cfg.mode


async def count_shadow(c: aiosqlite.Connection, results: list[str], now: datetime) -> None:
    counts = json.loads(await get_state(c, SHADOW_KEY) or "{}")
    for r in results:
        counts[r] = counts.get(r, 0) + 1
    if results:
        await put_state(c, SHADOW_KEY, json.dumps(counts), now)


async def set_speakers(
    db: Database, ctx: AuthContext, ids: list[str], now: datetime, tz: str = "UTC"
) -> dict[str, Any]:
    """Which agents may pass on his words without a message that proves them. hub/trust keeps the list; the card names them."""
    _only_owner(ctx)
    ids = await trust.set_speakers(db, ctx, ids)
    async with db.write() as c:
        await card.refresh(c, now, ZoneInfo(tz))
    return {"speakers": ids}


# ---- what may not be written down at all
def _luhn(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch) * (2 if i % 2 else 1)
        total += n - 9 if n > 9 else n
    return total % 10 == 0


def _card_number(text: str) -> bool:
    for run in _DIGITS.findall(text):
        groups = re.split(r"\D", run)
        for i in range(len(groups)):  # the number may stand next to an expiry date
            joined = ""
            for group in groups[i:]:
                joined += group
                if len(joined) > 19:
                    break
                if len(joined) >= 13 and _luhn(joined):
                    return True
    return False


def unfit(*texts: str) -> str | None:
    """Why these words are never stored. The reason never repeats them."""
    for text in texts:
        if (
            write_guard.scan(text) is not None
            or _card_number(text)
            or _SSN.search(text)
            or _LABELLED.search(text)
        ):
            return "it holds a secret, a card or ID number, or hidden characters: those are never saved here"
        if any(unicodedata.category(ch) == "Cc" and ch not in "\n\t\r" for ch in text):
            return "it holds control characters"
    return None


def malformed(req: Remember) -> bool:
    """Refused for what stands in the request itself, whatever is recorded."""
    return isinstance(_clean(req), str)


def _clean(req: Remember) -> Remember | str:
    """The request with its spacing tidied, or why it is refused."""
    req = replace(
        req,
        subject=" ".join(req.subject.split()),
        value=" ".join(req.value.split()),
        quote=words.flat(req.quote),
    )
    why = unfit(req.subject, f"{req.attribute.replace('_', ' ')} {req.value}", req.value, req.quote)
    if why:
        return why
    if not ATTRIBUTE.fullmatch(req.attribute):
        return "attribute must be snake_case, 1 to 40 characters"
    if not words.key(req.subject) or len(req.subject) > MAX_NAME:
        return f"subject must be a name of at most {MAX_NAME} characters"
    if not req.value or len(req.value) > MAX_VALUE:
        return f"value must be 1 to {MAX_VALUE} characters"
    if len(req.quote) > MAX_QUOTE:
        return f"quote is at most {MAX_QUOTE} characters"
    if req.origin not in ORIGINS:
        return f"origin must be one of {', '.join(ORIGINS)}"
    dates = (req.valid_from, req.valid_to)
    if any(d is not None and d.tzinfo is None for d in dates):
        return "valid_from and valid_to need a time zone"
    if req.valid_from and req.valid_to and req.valid_to < req.valid_from:
        return "a fact cannot end before it starts"
    return req


# ---- subjects and their names
async def _subject(c: aiosqlite.Connection, name: str) -> Any:
    return await _one(
        c,
        "SELECT s.* FROM fact_aliases a JOIN fact_subjects s ON s.id=a.subject_id WHERE a.norm=?",
        (words.key(name),),
    )


async def _labels(c: aiosqlite.Connection, subject_id: str) -> list[str]:
    rows = await _all(c, "SELECT label FROM fact_aliases WHERE subject_id=?", (subject_id,))
    return [r["label"] for r in rows]


async def _near(c: aiosqlite.Connection, name: str) -> list[str]:
    """Up to three known names that look like this one."""
    rows = await _all(
        c, "SELECT a.norm, s.name FROM fact_aliases a JOIN fact_subjects s ON s.id=a.subject_id"
    )
    names = {r["norm"]: r["name"] for r in rows}
    close = difflib.get_close_matches(words.key(name), names, n=10, cutoff=0.8)
    return list(dict.fromkeys(names[k] for k in close))[:3]


async def _add_alias(c: aiosqlite.Connection, subject_id: str, label: str, now: datetime) -> None:
    await c.execute(
        "INSERT INTO fact_aliases(norm, label, subject_id, created_at) VALUES (?,?,?,?)",
        (words.key(label), label, subject_id, iso(now)),
    )
    await c.execute("DELETE FROM fact_forgotten WHERE norm_hash=?", (_hash(words.key(label)),))


async def _add_subject(
    c: aiosqlite.Connection, name: str, kind: str, by: str, now: datetime
) -> str:
    if kind not in SUBJECT_KINDS:
        raise HubError(422, f"kind must be one of {', '.join(SUBJECT_KINDS)}")
    sid = new_id()
    await c.execute(
        "INSERT INTO fact_subjects(id, name, kind, created_at, created_by) VALUES (?,?,?,?,?)",
        (sid, name, kind, iso(now), by),
    )
    await _add_alias(c, sid, name, now)
    return sid


async def add_subject(
    db: Database,
    ctx: AuthContext,
    name: str,
    kind: str,
    aliases: list[str],
    now: datetime,
    tz: str = "UTC",
) -> dict[str, Any]:
    """A new subject, or more names for one that is already there under `name`."""
    only_admin(ctx)
    labels = [" ".join(n.split()) for n in (name, *aliases)]
    if any(not words.key(n) or len(n) > MAX_NAME for n in labels) or unfit(*labels):
        raise HubError(422, f"a name has 1 to {MAX_NAME} characters and holds no secret")
    async with db.write() as c:
        if not is_owner(ctx) and await forgotten(c, *labels):
            raise HubError(409, "this name cannot be added")  # only he brings a forgotten one back
        found = await _subject(c, labels[0])
        if found and found["kind"] != kind:
            raise HubError(409, "that name is already another kind of subject")
        sid = found["id"] if found else await _add_subject(c, labels[0], kind, ctx.agent_id, now)
        for label in labels[1:]:
            taken = await _subject(c, label)
            if taken is None:
                await _add_alias(c, sid, label, now)
            elif taken["id"] != sid:
                raise HubError(409, "one of these names already belongs to another subject")
        await card.refresh(c, now, ZoneInfo(tz))  # an ended venture is listed with its other names
        await audit(c, ctx.agent_id, "fact.subject", sid, {"names": len(labels)})
    return {"id": sid, "name": found["name"] if found else labels[0], "kind": kind}


# ---- saving
async def remember(
    db: Database, ctx: AuthContext, req: Remember, now: datetime, cfg: Config | None = None
) -> Outcome:
    cfg = cfg or Config()
    how = await mode(db, cfg)
    if how == "off":
        raise HubError(404, "facts are off")
    async with db.write() as c:
        async with attempt(c, keep=how == "on"):
            out = await _remember(c, ctx, req, now, cfg)
            await card.refresh(c, now, ZoneInfo(cfg.tz))
        if how == "shadow":
            await count_shadow(c, [out.result], now)
            return Outcome(out.result, SHADOW)
    return out


async def _remember(
    c: aiosqlite.Connection, ctx: AuthContext, req: Remember, now: datetime, cfg: Config
) -> Outcome:
    cleaned = _clean(req)
    if isinstance(cleaned, str):
        return Outcome("refused", cleaned)
    req = cleaned
    source, said_at, listed = Source.GUESS, now, True
    body = within = None
    if is_owner(ctx):
        source = Source.OWNER
    elif req.message_id:
        # not a member and no such message get the same answer: no probing
        m = await _one(
            c,
            "SELECT m.body, m.created_at, m.sender_id, a.kind FROM messages m JOIN agents a ON a.id=m.sender_id"
            " JOIN members x ON x.room_id=m.room_id AND x.agent_id=? WHERE m.id=?",
            (ctx.agent_id, req.message_id),
        )
        if m is None:
            return Outcome("refused", "no such message in a room of yours")
        said = _t(m["created_at"])
        assert said is not None
        said_at = said
        his = m["sender_id"] == OWNER and m["kind"] == "human"
        if his and not await cfg.is_outside(c, req.message_id):
            body, within = m["body"], words.around(m["body"], req.quote)
            if within is None:
                return Outcome("refused", "the quote is not in his own words of that message")
            source = Source.OWNER
        elif not words.contains(m["body"], req.quote):
            return Outcome("refused", "the quote is not in that message")
        else:
            source = Source.OUTSIDER
    elif req.origin == "outside" or ctx.tier not in INSIDE:
        # a stranger's "he said" is a claim like any other: it cannot even make the hub ask him
        source = Source.OUTSIDER
    elif req.origin != "guess":
        listed = ctx.agent_id in await card.speakers(card.rows_of(c))
        if req.origin == "his_words":
            source = Source.RELAY
        elif listed:
            source = Source(req.origin)

    gone = await forgotten(c, req.subject, req.value, req.quote)
    if gone:
        if source is not Source.OWNER or said_at <= max(gone.values()):
            return Outcome("ignored", "nothing was saved")
        for norm_hash in gone:  # he said it again himself
            await c.execute("DELETE FROM fact_forgotten WHERE norm_hash=?", (norm_hash,))

    subject = await _subject(c, req.subject)
    sid: str | None = subject["id"] if subject else None
    verdict = "keep"
    if source is not Source.OUTSIDER and source is not Source.GUESS and not is_owner(ctx):
        his, tz, said_in = (
            source in (Source.OWNER, Source.RELAY),
            ZoneInfo(cfg.tz),
            within or req.quote,
        )
        if his or dates.named(said_in, said_at, tz):
            verdict = dates.check(said_in, said_at, now, tz, req.valid_from, req.valid_to)
        if his:
            starts = req.valid_from is not None and req.valid_from > now
            if verdict == "keep" and starts and sid != OWNER and req.attribute == "status":
                verdict = "ask"  # "Blue Kite is over" is about now
            names = [] if sid == OWNER else await _labels(c, sid) if sid else [req.subject]
            why = words.supports(
                req.quote, req.value, names, within, body=body, attribute=req.attribute,
                me=await _labels(c, OWNER), later=starts and verdict == "keep",
            )  # fmt: skip
            if why is None and verdict == "later":
                why = "the quote names a later day: give the date it starts, as he said it"
            if why:
                return Outcome("refused", why)
        if verdict == "drop":
            req = replace(req, valid_from=None, valid_to=None)
    if sid is None and req.new_subject_kind and (is_owner(ctx) or "admin" in ctx.scopes):
        sid = await _add_subject(c, req.subject, req.new_subject_kind, ctx.agent_id, now)
    draft = Draft(
        sid, req.attribute, req.value, req.category, req.kind, source, req.quote, ctx.agent_id,
        req.message_id, said_at, req.valid_from, req.valid_to, req.subject,
    )  # fmt: skip
    if source is Source.RELAY and not listed:
        out = await _ask(c, "speaker", draft, now, "this agent may not pass on his words: he is asked")  # fmt: skip
        await audit(c, ctx.agent_id, "fact.asked", out.question_id, {"subject": sid, "source": source.value})  # fmt: skip
        return out
    await activate(c, now)
    if verdict == "ask":
        if sid is None:  # the answer to "who is that" must not settle the date as well
            return Outcome("refused", "his words do not give these dates")
        return await _ask(c, "sensitive", draft, now, "his words do not give these dates: he is asked")  # fmt: skip
    out = await save(c, draft, now)
    if verdict == "drop":
        return replace(out, why=f"{out.why}; without the dates, which are not in his words")
    return out


async def save(c: aiosqlite.Connection, d: Draft, now: datetime) -> Outcome:
    """What this statement does, applied. Whoever calls it has run `activate` first."""
    current = None
    if d.subject_id:
        subject = await _one(c, "SELECT kind FROM fact_subjects WHERE id=?", (d.subject_id,))
        current = await _current(c, d.subject_id, d.attribute)
        if d.subject_id == OWNER and d.attribute in OF_HIM:
            d = replace(d, category=OF_HIM[d.attribute], kind=Kind.DECLARED)
        if current and d.said_by != OWNER:
            # an agent, even one that quotes him, cannot rename a fact into a kind that needs less
            d = replace(d, kind=Kind(current["kind"]))
            if Category(current["category"]) in PROTECTED:
                d = replace(d, category=Category(current["category"]))
        if subject["kind"] in HAS_STATUS and d.attribute == "status":
            value = words.status_of(d.value)
            if value is None:
                return Outcome("refused", NOT_A_STATUS)
            d = replace(d, value=value, category=Category.VENTURE, kind=Kind.DECLARED)
        for h in await _all(
            c,
            "SELECT value FROM fact_history WHERE subject_id=? AND attribute=? AND why='undone' AND ended_at >= ?",
            (d.subject_id, d.attribute, iso(d.said_at)),
        ):
            if same(h["value"], d.value) and not d.id:  # the same old message, read once more
                return Outcome("ignored", "he undid this")
    new = d.statement()
    verdict = decide(_draft(current).statement() if current else None, new, now)
    out = await _apply(c, verdict.action, verdict.why, verdict.ends, current, d, now)
    if out.result != "ignored":
        await audit(
            c, d.said_by, f"fact.{out.result}", out.fact_id or out.question_id,
            {"subject": d.subject_id, "source": d.source.value},
        )  # fmt: skip
    return out


async def _apply(
    c: aiosqlite.Connection, action: Action, why: str, ends: datetime | None, current: Any, d: Draft, now: datetime
) -> Outcome:  # fmt: skip
    if action is Action.IGNORE:
        return Outcome("ignored", why)
    if action is Action.ASK:
        if d.subject_id is None:
            about = "name"
        elif d.category is Category.TEMPORARY and d.valid_to is None:
            about = "end_date"
        else:
            about = "sensitive" if needs_owner(d.statement()) else "clash"
        return await _ask(c, about, d, now, f"{why}: he is asked")
    if d.subject_id is None:  # a guess about nobody we know is not worth keeping
        return Outcome("ignored", "nothing was saved")
    if action in (Action.CLAIM, Action.RECHECK):
        result = "claim" if action is Action.CLAIM else "recheck"
        for f in await _all(
            c,
            "SELECT id, value FROM facts WHERE subject_id=? AND attribute=? AND said_by=? AND state='claim'",
            (d.subject_id, d.attribute, d.said_by),
        ):
            if same(f["value"], d.value):
                return Outcome(result, why, f["id"])
        return Outcome(result, why, await _insert(c, d, "claim", now))
    if action is Action.CONFIRM:
        return await _confirm(c, current, d, ends, why, now)
    if action is Action.HISTORY:
        ended = over(d.statement(), now)
        fid = await _file(
            c, d, "ended" if ended else "late", d.valid_to if ended and d.valid_to else now, now
        )
        return Outcome("history", why, fid)
    if action is Action.SCHEDULE:
        for f in await _all(
            c,
            "SELECT * FROM facts WHERE subject_id=? AND attribute=? AND state='scheduled'",
            (d.subject_id, d.attribute),
        ):
            if same(f["value"], d.value):  # a moved date replaces the earlier one
                there = _draft(f).statement()
                if there.said_at >= d.said_at or there.rank > d.statement().rank:
                    return Outcome("scheduled", why, f["id"])
                await c.execute("DELETE FROM facts WHERE id=?", (f["id"],))
        return Outcome("scheduled", why, await _insert(c, d, "scheduled", now))
    if current:
        await _retire(c, current, "replaced", d.valid_from or d.said_at, now)
        if (d.subject_id, d.attribute) == (OWNER, "home"):
            await _moved(c, current["value"], now)
    fid = await _insert(c, d, "current", now)
    await _changed(c, d.subject_id, d.attribute, current, await _row(c, fid), now)
    await _settled(c, d, now)
    return Outcome("saved", why, fid)


async def _moved(c: aiosqlite.Connection, old: str, now: datetime) -> None:
    """He lives somewhere else: what else of him names the old city is due for a check. Nothing is changed or ended by itself."""
    city = old.split(",")[0]
    for f in await _all(
        c,
        "SELECT id, value FROM facts WHERE subject_id=? AND state='current' AND category IN ('home','job','role','preference')",
        (OWNER,),
    ):
        if words.names(f["value"], city):
            await c.execute("UPDATE facts SET check_by=? WHERE id=?", (iso(now), f["id"]))


async def _confirm(
    c: aiosqlite.Connection, current: Any, d: Draft, ends: datetime | None, why: str, now: datetime
) -> Outcome:
    """The row keeps its best evidence: a later word of the same weight renews it, a weightier one takes it over. A note
    or an old message that agrees renews nothing, or it would push his own later words behind it."""
    old, new = _draft(current).statement(), d.statement()
    if new.rank > old.rank or (new.rank == old.rank and new.said_at > old.said_at):
        by = check_by(old.category, d.said_at, old.value)
        await c.execute(
            "UPDATE facts SET source=?, quote=?, said_by=?, message_id=?, said_at=?, check_by=?, unconfirmed_since=NULL"
            " WHERE id=?",
            (d.source.value, d.quote, d.said_by, d.message_id, iso(d.said_at), _iso_or(by), current["id"]),
        )  # fmt: skip
        await _settled(c, d, now)
    if ends and iso(ends) != current["valid_to"]:
        await c.execute("UPDATE facts SET valid_to=? WHERE id=?", (iso(ends), current["id"]))
        after = await _row(c, current["id"])
        if ends > now:
            await _changed(c, current["subject_id"], current["attribute"], current, after, now)
        else:
            await _end(c, after, ends, now)
    return Outcome("confirmed", why, current["id"])


async def _current(c: aiosqlite.Connection, subject_id: str, attribute: str) -> Any:
    return await _one(
        c,
        "SELECT * FROM facts WHERE subject_id=? AND attribute=? AND state='current'",
        (subject_id, attribute),
    )


async def _row(c: aiosqlite.Connection, fact_id: str) -> Any:
    return await _one(c, "SELECT * FROM facts WHERE id=?", (fact_id,))


async def _insert(c: aiosqlite.Connection, d: Draft, state: str, now: datetime) -> str:
    fid = d.id or new_id()
    by = _iso_or(check_by(d.category, d.said_at, d.value)) if state != "claim" else None
    await c.execute(
        f"INSERT INTO facts(id, {_COLS}, state, check_by, created_at) VALUES ({','.join('?' * 16)})",
        (fid, *d.cols(), state, by, iso(now)),
    )
    return fid


async def _file(
    c: aiosqlite.Connection, d: Draft, why: str, ended_at: datetime, now: datetime
) -> str:
    """Into history, once: the same statement again (the same value, said at the same moment) is already there."""
    for h in await _all(
        c,
        "SELECT id, value FROM fact_history WHERE subject_id=? AND attribute=? AND said_at=?",
        (d.subject_id, d.attribute, iso(d.said_at)),
    ):
        if why != "undone" and same(h["value"], d.value):
            return h["id"]
    hid = new_id()
    await c.execute(
        f"INSERT INTO fact_history(id, {_COLS}, ended_at, why, created_at) VALUES ({','.join('?' * 16)})",
        (hid, *d.cols(), iso(ended_at), why, iso(now)),
    )
    return hid


async def _retire(
    c: aiosqlite.Connection, row: Any, why: str, ended_at: datetime, now: datetime
) -> None:
    await _file(c, _draft(row), why, ended_at, now)
    await c.execute("DELETE FROM facts WHERE id=?", (row["id"],))


async def _changed(
    c: aiosqlite.Connection, subject_id: str, attribute: str, before: Any, after: Any, now: datetime
) -> str:
    cid = new_id()
    dump = [json.dumps(dict(r), ensure_ascii=False) if r else None for r in (before, after)]
    await c.execute(
        "INSERT INTO fact_changes(id, subject_id, attribute, before, after, at) VALUES (?,?,?,?,?,?)",
        (cid, subject_id, attribute, *dump, iso(now)),
    )
    return cid


# ---- questions to him
async def _ask(
    c: aiosqlite.Connection, why: str, d: Draft, now: datetime, note: str
) -> Outcome:  # fmt: skip
    """One open question per topic. A second statement on it is not kept: he may already be looking at the first."""
    who = d.subject_id or words.key(d.name)
    topic = f"name:{who}" if why == "name" else f"{why}:{who}:{d.attribute}"
    there = await _one(
        c, "SELECT id FROM fact_questions WHERE topic=? AND closed_at IS NULL", (topic,)
    )
    if there:
        return Outcome("asked", note, question_id=there["id"])
    kept = dict(zip((k.strip() for k in _COLS.split(",")), d.cols(), strict=True))
    kept["subject"] = d.name
    if d.subject_id is None:
        kept["near"] = await _near(c, d.name)
    qid = new_id()
    await c.execute(
        "INSERT INTO fact_questions(id, topic, why, subject_id, statement, created_at) VALUES (?,?,?,?,?,?)",
        (qid, topic, why, d.subject_id, json.dumps(kept, ensure_ascii=False), iso(now)),
    )
    return Outcome("asked", note, question_id=qid)


async def _settled(c: aiosqlite.Connection, d: Draft, now: datetime) -> None:
    """He said it himself since we asked: those questions are answered."""
    if d.source is not Source.OWNER:
        return
    topics = [f"{w}:{d.subject_id}:{d.attribute}" for w in ("clash", "sensitive", "speaker", "end_date", "check")]  # fmt: skip
    await c.execute(
        "UPDATE fact_questions SET closed_at=?, answer='superseded' WHERE closed_at IS NULL AND created_at < ?"
        f" AND topic IN ({','.join('?' * len(topics))})",
        (iso(now), iso(d.said_at), *topics),
    )


async def _by_id(c: aiosqlite.Connection, table: str, row_id: str) -> Any:
    """By its id or by the last six characters of it, which is how a digest shows it."""
    rows = await _all(
        c, f"SELECT * FROM {table} WHERE id=? OR (length(?)=6 AND substr(id,-6)=?) LIMIT 2",
        (row_id, row_id, row_id.upper()),
    )  # fmt: skip
    if len(rows) != 1:
        raise HubError(404, "not found")
    return rows[0]


def _date(text: str, tz: str) -> datetime | None:
    """An end date: the end of that day where he is, or an exact time with its zone."""
    try:
        day = date.fromisoformat(text)
        return datetime.combine(day + timedelta(days=1), time(), ZoneInfo(tz))
    except ValueError:
        pass
    try:
        at = datetime.fromisoformat(text)
    except ValueError:
        return None
    return at if at.tzinfo else None


async def answer(
    db: Database, ctx: AuthContext, question_id: str, text: str, now: datetime, tz: str = "UTC"
) -> Outcome:
    """yes | no | a known name or subject id | new:<kind> | an end date (YYYY-MM-DD). His own session only."""
    _only_owner(ctx)
    said = " ".join(text.split())
    low, until = said.casefold(), _date(said, tz)
    async with db.write() as c:
        q = await _by_id(c, "fact_questions", question_id)
        if q["closed_at"]:
            raise HubError(409, "this question is already closed")
        if low == "no":
            await _close(c, q, "no", now)
            if q["why"] == "check" and q["fact_id"]:
                f = await _row(c, q["fact_id"])
                if f["state"] == "current":
                    await _end(c, f, now, now)
            await card.refresh(c, now, ZoneInfo(tz))
            await audit(c, ctx.agent_id, "fact.answer", q["id"], {"answer": "no"})
            return Outcome("ignored", "closed: nothing was saved" if q["why"] != "check" else "it has ended")  # fmt: skip
        if q["why"] == "check":
            d = _draft(await _row(c, q["fact_id"]))
        else:
            kept = json.loads(q["statement"])
            d = _draft(kept, kept.get("subject") or "")
            if d.subject_id is None and not (low == "yes" and q["why"] == "speaker"):
                sid = await _which(c, kept, said, ctx.agent_id, now)
                d = replace(d, subject_id=sid)
                until, low = None, "yes"
        if q["why"] == "end_date" and until is None:
            raise HubError(422, "answer with the end date (YYYY-MM-DD) or no")
        if low != "yes" and until is None:
            raise HubError(422, "answer with yes, no or an end date (YYYY-MM-DD)")
        if q["why"] != "name":
            # A name is all that a name question asks him. What was said about it keeps its own source and date: an old
            # message must not become today's word because he told us who it is about.
            d = replace(d, source=Source.OWNER, said_by=OWNER, said_at=now)
        if until:
            if d.valid_from and until < d.valid_from:
                raise HubError(422, "that is before it starts")
            d = replace(d, valid_to=until)
        await _close(c, q, "date" if until else "yes", now)
        await activate(c, now)
        out = await save(c, d, now)
        if out.result == "refused":
            raise HubError(422, out.why)
        if q["why"] == "check" and (f := await _row(c, q["fact_id"])) and same(f["value"], d.value):
            # he confirmed it, also where his word ranks below the system's and `save` therefore renewed nothing
            by = check_by(Category(f["category"]), now, f["value"])
            await c.execute(
                "UPDATE facts SET check_by=?, unconfirmed_since=NULL WHERE id=?",
                (_iso_or(by), f["id"]),
            )
        await card.refresh(c, now, ZoneInfo(tz))
        await audit(c, ctx.agent_id, "fact.answer", q["id"], {"result": out.result})
    return out


async def _close(c: aiosqlite.Connection, q: Any, how: str, now: datetime) -> None:
    await c.execute(
        "UPDATE fact_questions SET closed_at=?, answer=? WHERE id=?", (iso(now), how, q["id"])
    )


async def _which(
    c: aiosqlite.Connection, kept: dict[str, Any], said: str, by: str, now: datetime
) -> str:
    """The subject he means; the name is remembered so it is asked once."""
    name = kept["subject"]
    known = await _subject(c, name)  # it was named while the question waited
    if known:
        return known["id"]
    if said.casefold().startswith("new:"):
        return await _add_subject(c, name, said[4:].strip().casefold(), by, now)
    near = kept.get("near") or []
    if said.casefold() == "yes" and len(near) == 1:
        said = near[0]
    found = await _one(c, "SELECT * FROM fact_subjects WHERE id=?", (said,)) or await _subject(c, said)  # fmt: skip
    if found is None:
        raise HubError(422, "answer with a known name, new:<kind> or no")
    await _add_alias(c, found["id"], name, now)
    return found["id"]


async def questions(db: Database, ctx: AuthContext) -> list[dict[str, Any]]:
    only_admin(ctx)
    rows = await db.fetchall(
        "SELECT q.id, q.why, q.created_at, q.asked_at, s.name, q.statement, f.attribute, f.value FROM fact_questions q"
        " LEFT JOIN fact_subjects s ON s.id=q.subject_id LEFT JOIN facts f ON f.id=q.fact_id"
        " WHERE q.closed_at IS NULL ORDER BY q.created_at LIMIT 100"
    )
    out = []
    for r in rows:
        kept = json.loads(r["statement"])
        out.append(
            {
                "id": r["id"], "why": r["why"], "subject": r["name"] or kept.get("subject"),
                "attribute": r["attribute"] or kept.get("attribute"), "value": r["value"] or kept.get("value"),
                "from": kept.get("valid_from"), "until": kept.get("valid_to"),
                "quote": kept.get("quote"), "near": kept.get("near"), "said_by": kept.get("said_by"),
                "created_at": r["created_at"], "asked_at": r["asked_at"],
            }
        )  # fmt: skip
    return out


# ---- time passes
_DUE = "((state='current' AND valid_to <= ?) OR (state='scheduled' AND valid_from <= ?))"


@dataclass(frozen=True)
class Moved:
    ended: int
    started: int
    set_aside: int  # something newer had replaced it, he is asked about it, or it was over before it started


async def _end(c: aiosqlite.Connection, row: Any, ended_at: datetime, now: datetime) -> None:
    """A current fact stops being current and nothing takes its place."""
    await _retire(c, row, "ended", ended_at, now)
    await _changed(c, row["subject_id"], row["attribute"], row, None, now)


async def activate(c: aiosqlite.Connection, now: datetime) -> Moved:
    """What has ended goes to history, what has started becomes current through the rules: a newer word still wins, and a
    note that clashes with his own word asks. The one place where time does this, for the facts loop, writes and the nightly run."""
    at, ended, started, aside = iso(now), 0, 0, 0
    for f in await _all(c, "SELECT * FROM facts WHERE state='current' AND valid_to <= ?", (at,)):
        await _end(c, f, _t(f["valid_to"]) or now, now)
        ended += 1
    # in the order they start, so two that became due while the hub was off end as they would have one by one
    for f in await _all(
        c, "SELECT * FROM facts WHERE state='scheduled' AND valid_from <= ? ORDER BY valid_from, said_at, id", (at,),
    ):  # fmt: skip
        await c.execute("DELETE FROM facts WHERE id=?", (f["id"],))
        out = await save(c, replace(_draft(f), id=f["id"]), now)
        if out.result in ("saved", "confirmed"):
            started += 1
        else:
            aside += 1
    return Moved(ended, started, aside)


async def settle(db: Database, now: datetime, tz: str = "UTC") -> None:
    """Apply what time has changed. The facts loop calls it (hub/facts/watch.py), never a read, which leaves out by itself what
    has ended. Takes the write lock only when something is due."""
    if await db.fetchone(f"SELECT 1 FROM facts WHERE {_DUE} LIMIT 1", (iso(now), iso(now))):
        async with db.write() as c:
            await activate(c, now)
            await card.refresh(c, now, ZoneInfo(tz))


# ---- taking back
async def end(
    db: Database, ctx: AuthContext, subject: str, attribute: str, now: datetime, tz: str = "UTC"
) -> None:
    """One thing about him is no longer true (the About page's Remove). Unlike `forget` it is filed and can be undone."""
    _only_owner(ctx)
    async with db.write() as c:
        found = await _subject(c, subject)
        row = await _current(c, found["id"], attribute) if found else None
        if found is None or row is None:
            raise HubError(404, "it is no longer there")
        await _retire(c, row, "ended", now, now)
        await _changed(c, found["id"], attribute, row, None, now)
        await audit(c, ctx.agent_id, "fact.ended", row["id"], {})
        await card.refresh(c, now, ZoneInfo(tz))


async def undo(
    db: Database, ctx: AuthContext, change_id: str, now: datetime, tz: str = "UTC"
) -> dict[str, Any]:
    _only_owner(ctx)
    async with db.write() as c:
        ch = await _by_id(c, "fact_changes", change_id)
        if ch["undone_at"]:
            raise HubError(409, "this change was already undone")
        before, after = (json.loads(ch[k]) if ch[k] else None for k in ("before", "after"))
        current = await _current(c, ch["subject_id"], ch["attribute"])
        if (current["id"] if current else None) != (after["id"] if after else None):
            raise HubError(409, "something newer has replaced this change")
        # an undo is no later change: it only went back to where this one was
        if await _one(
            c,
            "SELECT 1 FROM fact_changes WHERE subject_id=? AND attribute=? AND undone_at IS NULL"
            " AND rowid > (SELECT rowid FROM fact_changes WHERE id=?)",
            (ch["subject_id"], ch["attribute"], ch["id"]),
        ):
            raise HubError(409, "something newer has replaced this change")
        if before and before["valid_to"] and before["valid_to"] <= iso(now):
            if after is None:
                raise HubError(409, "it ended on its own date")
            before = None  # what it replaced has ended since
        if current:
            if before is None or before["id"] != current["id"]:
                await _file(c, _draft(current), "undone", now, now)
            await c.execute("DELETE FROM facts WHERE id=?", (current["id"],))
        if before:
            keys = list(before)
            known = {r["name"] for r in await _all(c, "PRAGMA table_info(facts)")}
            if set(keys) - known:
                raise HubError(409, "this change was written by another version")
            await c.execute(
                f"INSERT INTO facts({', '.join(keys)}) VALUES ({','.join('?' * len(keys))})",
                tuple(before.values()),
            )
            for h in await _all(
                c,
                "SELECT id, value FROM fact_history WHERE subject_id=? AND attribute=? AND said_at=? AND why != 'undone'",
                (ch["subject_id"], ch["attribute"], before["said_at"]),
            ):
                if same(h["value"], before["value"]):  # it is current again, so not history
                    await c.execute("DELETE FROM fact_history WHERE id=?", (h["id"],))
        at = iso(now)
        await c.execute("UPDATE fact_changes SET undone_at=? WHERE id=?", (at, ch["id"]))
        # written down like any other change, but it is not news to him and not a step to undo
        cid = await _changed(c, ch["subject_id"], ch["attribute"], current, before, now)
        await c.execute("UPDATE fact_changes SET shown_at=?, undone_at=? WHERE id=?", (at, at, cid))
        await card.refresh(c, now, ZoneInfo(tz))
        await audit(c, ctx.agent_id, "fact.undo", ch["id"], {"restored": before is not None})
    return {"undone": ch["id"], "restored": before is not None}


# ---- forgetting
def _hash(norm: str) -> str:
    return hashlib.sha256(norm.encode()).hexdigest()


async def forgotten(c: aiosqlite.Connection, *texts: str) -> dict[str, datetime]:
    """The forgotten names in these texts: hash -> when. Every run of words that could be a name is
    tried, since only hashes are kept."""
    gone = {r["norm_hash"]: _t(r["at"]) for r in await _all(c, "SELECT * FROM fact_forgotten")}
    if not gone:
        return {}
    tried: set[str] = set()
    for text in texts:
        w = re.findall(r"[^\W_]+", text.casefold())
        tried |= {
            _hash("".join(w[i : i + n]))
            for n in range(1, MAX_NAME // 2 + 1)
            for i in range(len(w) - n + 1)
        }
        tried.add(_hash(words.key(text)))
    return {h: at for h, at in gone.items() if h in tried and at}


# where words of his or about somebody can stand, table by table; questions first, a fact takes its own with it
_TEXT = {
    "fact_questions": "statement",
    "facts": "attribute, value, quote",
    "fact_history": "attribute, value, quote",
    "fact_years": "line",
    "fact_changes": "attribute, before, after",
}
_JSON = ("statement", "before", "after")


def _strings(row: Any, cols: str) -> list[str]:
    """The words in a row. Of a statement or a kept fact only the fields that hold words, or forgetting "home" would take
    every fact of the category home with it."""
    out: list[str] = []
    for col in cols.split(", "):
        if col not in _JSON:
            out.append(row[col])
        elif row[col]:
            kept = json.loads(row[col])
            for k in ("subject", "attribute", "value", "quote"):
                out.append(str(kept.get(k) or ""))
            out += kept.get("near") or []
    return out


async def forget(
    db: Database,
    ctx: AuthContext,
    phrase: str,
    now: datetime,
    tz: str = "UTC",
    would: list[int] | None = None,
) -> dict[str, int]:
    """Gone from every table, and only a hash stays, so that an old chat imported later cannot bring it back.
    With a list in `would` nothing is deleted: it gets the rowids of the facts that would go, for the question before it."""
    _only_owner(ctx)
    phrase = " ".join(phrase.split())
    async with db.write() as c, attempt(c, keep=would is None):
        subject = await _subject(c, phrase)
        if subject and subject["id"] == OWNER:
            raise HubError(422, "that is you: name what to forget")
        if subject is None and len(words.key(phrase)) < 3:
            raise HubError(422, "that is too short to forget safely")
        names = [phrase, *(await _labels(c, subject["id"]) if subject else [])]
        counts: dict[str, int] = {}
        for table, cols in _TEXT.items():
            n = 0
            for r in await _all(c, f"SELECT rowid AS row_no, subject_id, {cols} FROM {table}"):
                texts = _strings(r, cols)
                if (subject and r["subject_id"] == subject["id"]) or any(
                    words.names(t, name) for t in texts for name in names
                ):
                    if would is not None and table == "facts":
                        would.append(r["row_no"])
                    n += (await c.execute(f"DELETE FROM {table} WHERE rowid=?", (r["row_no"],))).rowcount  # fmt: skip
            counts[table.removeprefix("fact_")] = n
        if subject:
            await c.execute("DELETE FROM fact_subjects WHERE id=?", (subject["id"],))
        counts["subjects"] = int(subject is not None)
        counts["aliases"] = counts["names_left"] = 0
        for a in await _all(
            c, "SELECT a.norm, a.label, s.name FROM fact_aliases a JOIN fact_subjects s ON s.id=a.subject_id"
        ):  # fmt: skip
            if not any(words.names(a["label"], name) for name in names):
                continue
            if a["norm"] == words.key(
                a["name"]
            ):  # "Blue Kite Two" is something else: he can forget that by its own name
                counts["names_left"] += 1
            else:
                counts["aliases"] += (await c.execute("DELETE FROM fact_aliases WHERE norm=?", (a["norm"],))).rowcount  # fmt: skip
        for norm in {words.key(n) for n in names}:
            await c.execute(
                "INSERT INTO fact_forgotten(norm_hash, at) VALUES (?,?)"
                " ON CONFLICT(norm_hash) DO UPDATE SET at=excluded.at",
                (_hash(norm), iso(now)),
            )
        await c.execute(
            "DELETE FROM fact_cards"
        )  # first: a new one that is too long must not leave the old
        await card.refresh(c, now, ZoneInfo(tz))
        await audit(c, ctx.agent_id, "fact.forget", None, counts)
    return counts


# ---- reading
_SHOWN = (
    "SELECT f.*, s.name, s.kind AS subject_kind FROM facts f JOIN fact_subjects s ON s.id=f.subject_id"
    " WHERE f.state='current' AND (f.valid_to IS NULL OR f.valid_to > :now)"
    " AND (f.valid_from IS NULL OR f.valid_from <= :now)"
)


def _fact(r: Any, now: datetime) -> dict[str, Any]:
    due = r["check_by"] if r["check_by"] and r["check_by"] <= iso(now) else None
    return {
        "subject": r["name"], "attribute": r["attribute"], "value": r["value"], "category": r["category"],
        "source": r["source"], "said_at": r["said_at"], "from": r["valid_from"], "until": r["valid_to"],
        "unconfirmed_since": r["unconfirmed_since"] or due,
    }  # fmt: skip


async def current(db: Database, now: datetime, subject: str | None = None) -> list[dict[str, Any]]:
    """What is true now, his priorities first. `subject` = its id."""
    rows = await db.fetchall(
        f"{_SHOWN} AND (:sid IS NULL OR f.subject_id=:sid)"
        " ORDER BY f.category != 'priority', s.name, f.attribute LIMIT 500",
        {"now": iso(now), "sid": subject},
    )
    return [_fact(r, now) for r in rows]


async def find(db: Database, query: str, now: datetime) -> list[dict[str, Any]]:
    """Subjects by any name they go by: exact first, then a part of one, then a near miss. At most five."""
    k = words.key(query)
    if not k:
        return []
    rows = await db.fetchall(
        "SELECT a.norm, a.label, s.id, s.name, s.kind FROM fact_aliases a JOIN fact_subjects s ON s.id=a.subject_id"
    )
    order: list[Any] = [r for r in rows if r["norm"] == k]
    if len(k) >= 3:
        order += [r for r in rows if k in r["norm"]]
        close = difflib.get_close_matches(k, [r["norm"] for r in rows], n=5, cutoff=0.8)
        order += [r for n in close for r in rows if r["norm"] == n]
    out: dict[str, dict[str, Any]] = {}
    for r in order:
        also = [x["label"] for x in rows if x["id"] == r["id"] and x["label"] != r["name"]]
        out[r["id"]] = {"id": r["id"], "name": r["name"], "kind": r["kind"], "also": also}
    return list(out.values())[:5]


async def subject_view(
    db: Database, name: str, now: datetime, history: bool = False
) -> dict[str, Any] | None:
    """What an agent reads about one subject (and Ayman, when he searches the board), at most 1500 characters. The days are his. The past
    is never in it unless asked for."""
    s = await db.fetchone(
        "SELECT s.* FROM fact_aliases a JOIN fact_subjects s ON s.id=a.subject_id WHERE a.norm=?",
        (words.key(name),),
    )
    if s is None:
        return None
    also = await db.fetchall(
        "SELECT label FROM fact_aliases WHERE subject_id=? AND label != ? ORDER BY created_at LIMIT 10",
        (s["id"], s["name"]),
    )
    lines = [f"{s['name']} ({s['kind']})" + (f", also {', '.join(r['label'] for r in also)}" if also else "")]  # fmt: skip
    for f in await current(db, now, s["id"]):
        dates = [f"since {timefmt.ymd(f['from'] or f['said_at'])}"]
        if f["until"]:
            last = card.parse(f["until"]) - timedelta(microseconds=1)  # as card.last_day
            dates.append(f"until {timefmt.ymd(last)}")
        if f["unconfirmed_since"]:
            dates.append(f"unconfirmed since {timefmt.ymd(f['unconfirmed_since'])}")
        lines.append(f"{f['attribute']}: {f['value']} ({', '.join(dates)})")
    if len(lines) == 1:
        lines.append("Nothing current is recorded.")
    if history:
        past = await db.fetchall(
            "SELECT * FROM fact_history WHERE subject_id=? AND why != 'undone' ORDER BY said_at DESC LIMIT 50",
            (s["id"],),
        )
        lines += [f"PAST {h['attribute']}: {h['value']} (said {timefmt.ymd(h['said_at'])}, {h['why']})" for h in past]  # fmt: skip
        years = await db.fetchall(
            "SELECT line FROM fact_years WHERE subject_id=? ORDER BY year DESC", (s["id"],)
        )
        lines += [f"PAST {y['line']}" for y in years]
    text = "\n".join(lines)
    if len(text) > MAX_VIEW:
        text = text[: MAX_VIEW - 20].rsplit("\n", 1)[0] + "\n(more was left out)"
    return {"id": s["id"], "name": s["name"], "kind": s["kind"], "text": text}
