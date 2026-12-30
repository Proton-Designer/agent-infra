"""The mailbox, every 30 s: what is new since the cursor, judged by rules.py, on the board by hub/items/store.py.

Header fields are all that is asked for, with two exceptions, and of neither is any text kept, logged or put into an error: the
body of a travel mail when `open_matched_mail` is on (travel.py takes flight, gate, date, time and status out of it), and the
calendar part of an invitation that becomes an item (its UID and start, to find the call it is about).

First switch-on: the cursor is now, no old mail is looked at. Cursor too old for Google (404): everything since the last good
pass is listed again; a mail met twice is one item by its aliases, and is counted once.

What the sorter is to see (hub/sources): every new mail's id goes to the sort queue in the transaction that stores the batch,
except of security mails and the hub's own, of which only the number of the day is kept, and of what `rules.ignored` says,
which leaves no trace. With `items=False` the mailbox
is read for the queue only: nothing is put on the board.

Every batch moves the cursor in the transaction that stores its mails, so what stops a pass (a crash, a rate limit) costs
nothing already done. A pass reads READS mails at most: Google allows about 300 a minute, and the sender's clock waits for the
pass. While a list made after a lost cursor is worked off, the cursor reads "<where to go on after it>:<hash of the last mail done>".

A flight on his calendar is changed only by a sender on one of his two lists; one known from mails alone, by the sender it is
known from. Any verified stranger can write "flight AB1234 is cancelled": that is "tap to read".

Two rules about time. A mail about a call never says when that call is: it only adds its ids. A flight's gate and status come from
mails only, so a newer mail counts even when the calendar's copy changed after it; its time counts only when it is the newest word."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from hub.bridges.gmail import GmailMessage, _decode, _walk
from hub.bridges.mailtext import html_to_text, scrub
from hub.collectors import ids, rules, travel
from hub.collectors.config import Config, open_mail
from hub.collectors.google import Google, GoogleError, pages
from hub.db.conn import Database
from hub.items import plan, store
from hub.items.plan import Notice
from hub.items.sender import Sender, push_id
from hub.items.store import Alias, Seen, iso, when
from hub.sources import hand as handing

log = logging.getLogger("hub.collectors")

NAME = "mail"
PAGES = 20  # of 500 ids
BATCH = 50  # mails read, then written in one transaction
READS = 100  # mails of one pass; what is left waits for the next
OVERLAP = timedelta(
    hours=1
)  # listed again after a lost cursor: a mail can turn up later than its own date
PAST_CALL = timedelta(hours=24)  # how long after a call its recording may come
NO_VERSION = datetime(1970, 1, 1, tzinfo=UTC)  # older than anything: fills blanks, changes nothing
PEOPLE_KEY, PEOPLE_ALIAS = "collect_people", ("system", "people")
TITLE_MAX = 200

PRIVATE = ""  # in place of the id of a mail the sorter does not get (private, or it could not be judged): it is counted only


@dataclass(frozen=True)
class Taken:
    """A mail that matters, with all that is kept of it."""

    id: str
    aliases: tuple[Alias, ...]
    at: datetime
    verdict: rules.Verdict
    subject: str
    origin: str  # hash of the sender's domain
    trip: travel.Trip | None = None


async def run_once(
    db: Database,
    sender: Sender | None,
    google: Google,
    now: datetime,
    cfg: Config,
    *,
    name: str = NAME,
    items: bool = True,
) -> None:
    """One pass over the mailbox whose cursor is in `collectors` under `name`. Raises GoogleError; what was stored before that
    stays, and the cursor does not move. `sender` may be None only with `items=False`."""
    row = await db.fetchone(
        "SELECT on_since, last_ok, cursor FROM collectors WHERE name=?", (name,)
    )
    if row is None or row["on_since"] is None:
        return
    hand = await handing.begin(db, name, cfg)
    if hand is None:
        return
    if not row["last_ok"] or not row["cursor"]:
        new, cursor = [], str((await google.profile())["historyId"])
    else:
        since = when(row["last_ok"])
        began = when(row["on_since"])
        assert since is not None and began is not None
        new, cursor = await _new(google, row["cursor"], max(since - OVERLAP, began))
    lists = await rules.load_lists(db)
    opened = items and await open_mail(db, cfg)
    for i in range(0, min(len(new), READS), BATCH):
        taken: list[Taken] = []
        people: list[str] = []
        found: list[tuple[str, str, datetime]] = []  # for the queue: mail, conversation, time
        batch = new[i : i + BATCH]
        for message_id, _ in batch:
            if await handing.stopped(db, hand):
                return
            try:
                got, pointer = await _read(google, message_id, lists, cfg, opened, items)
            except GoogleError:
                raise
            except Exception as e:  # noqa: BLE001  one odd mail must not hold up all others: it is counted instead
                log.error("a mail could not be judged: %s", type(e).__name__)
                got, pointer = True, (PRIVATE, PRIVATE, now)  # not queued, and counted there too
            if pointer:
                found.append(pointer)
            if isinstance(got, Taken):
                taken.append(got)
            elif got:
                people.append(message_id)
        async with db.write() as c:
            if await handing.stopped(db, hand):
                return
            if items:
                assert sender is not None
                for t in sorted(taken, key=lambda t: t.at):
                    await _keep(c, sender, t, now, cfg)
                await _count(c, sender, people, now, cfg)
            for message_id, thread_id, at in found:
                if message_id == PRIVATE:
                    await handing.count_private(db, c, hand, cfg, at)
                    continue
                await handing.put(db, c, hand, cfg, message_id, thread_id, at, now)
            await c.execute(
                "UPDATE collectors SET cursor=? WHERE name=? AND on_since IS NOT NULL",
                (batch[-1][1], name),
            )
    if len(new) > READS:
        return  # not a complete pass: a hub that is far behind says so after 10 min
    async with db.write() as c:
        if not await handing.stopped(db, hand):
            await store.collector_ok(c, name, now, cursor)


# ---- what is new -----------------------------------------------------------------------------
async def _new(google: Google, cursor: str, since: datetime) -> tuple[list[tuple[str, str]], str]:
    """Oldest first, each with the cursor to keep once it is done, and the cursor for when all are."""
    cursor, _, done = cursor.partition(":")
    if done:
        return await _again(google, cursor, since, done)
    try:
        got, whole = await pages(lambda p: google.history(cursor, p), PAGES)
        records = [r for page in got for r in page.get("history", [])]
        if not whole and not records:  # nothing to go on after
            raise GoogleError("gone", "history_too_long")
    except GoogleError as e:
        if e.kind != "gone":
            raise
        # the mailbox as it is before the listing: what arrives meanwhile is met twice, not missed
        cursor = str((await google.profile())["historyId"])
        return await _again(google, cursor, since, "")
    new: dict[str, str] = {}
    before = cursor
    for r in records:
        # Google may leave the labels out here: then the mail itself is asked
        added = [
            a["message"]["id"]
            for a in r.get("messagesAdded", [])
            if not rules.ignored(a["message"].get("labelIds", []))
        ]
        for message_id in added:  # a record is done with the last of its mails
            new.setdefault(message_id, r["id"] if message_id == added[-1] else before)
        before = r["id"]
    # the first page's id: later mails may have come in between two pages. Cut short: go on after the last one read
    after = got[0]["historyId"] if whole else before
    return [(m, str(mark)) for m, mark in new.items()], str(after)


async def _again(
    google: Google, cursor: str, since: datetime, done: str
) -> tuple[list[tuple[str, str]], str]:
    """Everything since then (Google lists the newest first), but what comes after the mail `done`, if that is still there."""
    got, whole = await pages(lambda p: google.messages(since, p), PAGES)
    if not whole:
        log.warning("mail: more than %d pages since the last pass, the oldest are left out", PAGES)
    listed = [m["id"] for page in got for m in page.get("messages", [])]
    new = [(m, f"{cursor}:{_hash(m)}") for m in dict.fromkeys(reversed(listed))]
    at = next((n for n, (_, mark) in enumerate(new, 1) if mark == f"{cursor}:{done}"), 0)
    return new[at:], cursor


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _message(raw: dict[str, Any]) -> GmailMessage:
    payload = raw.get("payload") or {}
    return GmailMessage(
        raw["id"],
        raw.get("threadId", ""),
        [(h["name"], h["value"]) for h in payload.get("headers", [])],
        internal_date_ms=int(raw.get("internalDate", 0)),
        extra={"labels": raw.get("labelIds", [])},
    )


async def _read(
    google: Google,
    message_id: str,
    lists: rules.Lists,
    cfg: Config,
    opened: bool,
    items: bool,
) -> tuple[Taken | bool, tuple[str, str, datetime] | None]:
    """What the mail is worth (an item, True = a line in the count, False = nothing), and its place in the sort queue."""
    try:
        m = _message(await google.message(message_id, False))
    except GoogleError as e:
        if e.kind == "gone":  # deleted meanwhile
            return False, None
        raise
    if rules.ignored(rules.labels(m)):
        return False, None
    verdict = rules.judge(m, lists, cfg.hub_mail)
    came = datetime.fromtimestamp(m.internal_date_ms / 1000, UTC)
    if verdict.what in ("security", "own"):
        return False, (PRIVATE, PRIVATE, came)
    pointer = (m.id, m.thread_id or m.id, came)
    if not items:
        return False, pointer
    if verdict.what not in rules.ITEM:
        return verdict.what == "person", pointer
    subject, at = rules.subject_of(m), datetime.fromtimestamp(m.internal_date_ms / 1000, UTC)
    aliases: list[Alias] = [("gmail", m.id)]
    if own_id := (m.header("Message-ID") or [""])[0].strip():
        aliases.append(("message_id", own_id[:500]))
    trip = None
    if verdict.what == "travel":
        trip = travel.parse(subject, at)
        if opened and not (trip and trip.day and trip.says_something):
            text = await _body(google, m.id)
            trip = travel.parse(f"{subject}. {text}", at)
    elif verdict.what == "mail" and _is_invitation(m, subject):
        aliases += await _invited_to(google, m.id, cfg.tz)
    domain = (rules.sender_of(m) or "").rpartition("@")[2]
    taken = Taken(
        m.id,
        tuple(aliases),
        at,
        verdict,
        subject[:TITLE_MAX],
        _hash(domain),
        trip,
    )
    return taken, pointer


async def _body(google: Google, message_id: str) -> str:
    parts: dict[str, str] = {}
    try:
        raw = await google.message(message_id, True)
        _walk(raw.get("payload") or {}, parts)
    except ValueError:  # not base64: nothing to read, and the error would quote it
        return ""
    html = re.sub(r"(?i)</t[dh]>", " ", parts.get("text/html", ""))
    return scrub(parts.get("text/plain") or html_to_text(html))[:50_000]


# ---- invitations -----------------------------------------------------------------------------
_INVITING = re.compile(
    r"(?i)^\s*(?:(?:updated |canceled |cancelled )?(?:invitation|event)|accepted|declined|tentative\w*)\b.*:"
)


def _is_invitation(m: GmailMessage, subject: str) -> bool:
    kind = " ".join([*m.header("Content-Type"), *m.header("Content-Class")]).lower()
    return bool(
        _INVITING.match(subject)
        or "text/calendar" in kind
        or "calendarmessage" in kind
        or any("calendar-notification@google.com" in v.lower() for v in m.header("Sender"))
    )


async def _invited_to(google: Google, message_id: str, tz: str) -> list[Alias]:
    raw = await google.message(message_id, True)
    waiting = [raw.get("payload") or {}]
    while waiting:
        part = waiting.pop()
        waiting += part.get("parts") or []
        data = (part.get("body") or {}).get("data")
        if data and part.get("mimeType") == "text/calendar":
            try:
                return ics_aliases(_decode(data), tz)
            except (ValueError, ZoneInfoNotFoundError):
                return []
    return []


def ics_aliases(text: str, tz: str) -> list[Alias]:
    """The event it is about: UID, and the date meant (RECURRENCE-ID for one date of a series, else its start)."""
    event = re.search(r"BEGIN:VEVENT\s(.*?)END:VEVENT", re.sub(r"\r?\n[ \t]", "", text), re.S)
    fields: dict[str, tuple[str, str]] = {}
    for line in event[1].splitlines() if event else []:
        name, colon, value = line.partition(":")
        key, _, params = name.partition(";")
        if colon and key.upper() in ("UID", "DTSTART", "RECURRENCE-ID", "RRULE"):
            fields.setdefault(key.upper(), (params, value.strip()))
    if "UID" not in fields or "DTSTART" not in fields:
        return []
    params, value = fields.get("RECURRENCE-ID") or fields["DTSTART"]
    zone = re.search(r"TZID=\"?([^\";:]+)", params)
    if len(value) == 8:
        start = datetime.strptime(value, "%Y%m%d").replace(tzinfo=ZoneInfo(tz))
    elif value.endswith("Z"):
        start = datetime.strptime(value, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    else:
        start = datetime.strptime(value, "%Y%m%dT%H%M%S").replace(
            tzinfo=ZoneInfo(zone[1] if zone else tz)
        )
    single = "RECURRENCE-ID" not in fields and "RRULE" not in fields
    return ids.ical_aliases(fields["UID"][1], start, single=single)


# ---- onto the board --------------------------------------------------------------------------
async def _keep(
    c: aiosqlite.Connection, sender: Sender, t: Taken, now: datetime, cfg: Config
) -> None:
    t = await _without_a_strange_id(c, t)
    if t.verdict.what == "travel":
        if t.trip is None or not await _flight(c, sender, t, t.trip, now, cfg):
            seen = _seen(t, "flight", detail={"unparsed": True, "vouched": t.verdict.known or None})
            await sender.plan(c, await store.upsert(c, seen, now), now)
        return
    if t.verdict.what == "recording":
        call = await _call_of(c, t)
        if call:
            # an agent may have reported this very mail before: who has looked at it since then need not look again
            known = [i.created_at for a in t.aliases if (i := await ids.item_of(c, a))]
            kept = await store.get(c, await store.attach(c, call, t.aliases, now))
            if kept is not None and not kept.detail.get(store.RECORDING):
                # the call has something to review now (hub/owners): once, however many mails there are about it
                heard = {store.RECORDING: store.iso(min(known, default=now))}
                await store.upsert(c, replace(_seen(t, "recording", heard), title=None), now)
            return
    result = await store.upsert(c, _seen(t, t.verdict.what), now)
    await sender.plan(c, result, now)


async def _without_a_strange_id(c: aiosqlite.Connection, t: Taken) -> Taken:
    """The Message-ID is the sender's own text, and everybody who got a mail knows it. The board has it from another mail of this
    box: then this one is no copy of that, and must not touch its item (the call an invitation is about, say)."""
    aliases = []
    for alias in t.aliases:
        item = await ids.item_of(c, alias) if alias[0] == "message_id" else None
        if item:
            async with c.execute(
                "SELECT outside_id FROM item_aliases WHERE item_id=? AND source='gmail'", (item.id,)
            ) as cur:
                mails = {r["outside_id"] async for r in cur}
            if mails and t.id not in mails:
                continue
        aliases.append(alias)
    return replace(t, aliases=tuple(aliases))


def _seen(t: Taken, kind: str, detail: dict[str, Any] | None = None) -> Seen:
    return Seen(
        kind=kind,
        aliases=t.aliases,
        seen_at=NO_VERSION,
        severity="critical" if t.verdict.critical else "ordinary",
        title=t.subject,
        detail=detail or {},
        outside=True,
    )


async def _flight(
    c: aiosqlite.Connection,
    sender: Sender,
    t: Taken,
    trip: travel.Trip,
    now: datetime,
    cfg: Config,
) -> bool:
    """False: the mail did not say enough to be sure, so he has to look himself."""
    day = trip.day or await _day_on_board(c, trip.number, t.at.astimezone(ZoneInfo(cfg.tz)).date())
    if day is None or not trip.says_something:
        return False
    alias = store.flight_alias(trip.number, day.isoformat())
    if t.verdict.known:
        await ids.free_flight(c, alias, t.origin)
    item = await ids.item_of(c, alias)
    known = item.detail if item else {}
    if item and not t.verdict.known:
        # `origin` is a domain, and a list may hold one address of it, or no longer hold it
        if (
            known.get("vouched")
            or known.get("origin", t.origin) != t.origin
            or await ids.on_calendar(c, item.id)
        ):
            return False
    # a mail names the time at the airport. The calendar knows that zone; without it, his own
    tz = trip.tz or known.get("tz") or cfg.tz
    start, old_start = (
        datetime.combine(day, clock, ZoneInfo(tz)).astimezone(UTC) if clock else None
        for clock in (trip.departs, trip.old_departs)
    )
    as_of, mail_at = known.get("as_of", {}), when(known.get("mail_at"))
    newest = mail_at is None or t.at > mail_at
    if iso(t.at) < as_of.get("start_at", ""):
        start = None  # the calendar changed after this mail
    today = now.astimezone(ZoneInfo(tz)).date()
    soon = day <= today + timedelta(days=1) if start is None else start <= now + plan.NEAR
    change = (
        trip.gate_changed
        or trip.time_changed
        or trip.status is not None
        or (trip.gate and known.get("gate") not in (None, trip.gate))
        or (start and item and item.start_at not in (None, start))
    )
    seen = Seen(
        kind="flight",
        aliases=(alias, *t.aliases),
        # called off is said of the whole thing: Google's own rewrite of the event must not be newer than the airline's word
        seen_at=max(t.at, *(datetime.fromisoformat(at) for at in as_of.values() if at))
        if newest and trip.status == store.CANCELLED and as_of
        else t.at,
        # never by the word of a sender on none of his lists: anybody can write of a flight (hub/items/plan.py `from_stranger`)
        severity="critical"
        if t.verdict.critical or (t.verdict.known and soon and change)
        else "ordinary",
        start_at=start,
        detail={
            "flight": trip.number,
            "gate": trip.gate,
            "status": trip.status,
            "origin": t.origin,
            "vouched": t.verdict.known or None,
            "mail_at": iso(max(t.at, mail_at) if mail_at else t.at),
        },
        outside=True,
    )
    if newest and day >= today:
        # the board fills a blank without a word. When the mail itself says "changed", the blank gets what was there before
        # ("?" when nobody knows), so that the change is one
        before = {
            key: old or "?"
            for key, changed, old in (
                ("gate", trip.gate_changed, trip.old_gate),
                ("status", trip.status is not None, None),
            )
            if changed and not known.get(key)
        }
        moved = start if trip.time_changed and not (item and item.start_at) else None
        # he put the sender on a list after its first mails: said before a cancellation, too
        listed = item is not None and t.verdict.known and not known.get("vouched")
        if before or moved or listed:
            await store.upsert(
                c,
                replace(
                    seen,
                    severity="ordinary",
                    start_at=(old_start or moved - timedelta(minutes=1)) if moved else None,
                    # a cancellation keeps no detail of its own: whose word it is has to be there before
                    detail={
                        **before,
                        **{k: seen.detail[k] for k in ("flight", "origin", "vouched")},
                    },
                ),
                now,
            )
    result = await store.upsert(c, seen, now)
    if day >= today:
        await sender.plan(c, result, now)
    return True


async def _day_on_board(c: aiosqlite.Connection, number: str, sent: date) -> date | None:
    """A mail without a date means a flight of that day or the next: the one the board has, if it is only one."""
    days = [
        d
        for d in (sent, sent + timedelta(days=1))
        if await ids.item_of(c, store.flight_alias(number, d.isoformat()))
    ]
    return days[0] if len(days) == 1 else None


async def _call_of(c: aiosqlite.Connection, t: Taken) -> str | None:
    """The call a recording is of: by the meeting's id, else by its whole title in the subject. One that is over by now, and only
    if there is no doubt."""
    async with c.execute(
        "SELECT i.id, i.title, a.outside_id FROM items i LEFT JOIN item_aliases a ON a.item_id=i.id AND a.source='meeting'"
        " WHERE i.kind='calendar' AND i.all_day=0 AND i.start_at > ? AND i.start_at < ? ORDER BY i.start_at DESC",
        (iso(t.at - PAST_CALL), iso(t.at)),
    ) as cur:
        rows = list(await cur.fetchall())
    room = ids.room_id(t.subject)
    if room:
        for r in rows:
            if (r["outside_id"] or "").startswith(f"{room}|"):
                return r["id"]
        return None
    subject = f" {_words(t.subject)} "
    found = {
        r["id"]
        for r in rows
        if len(_words(r["title"])) >= 8 and f" {_words(r['title'])} " in subject
    }
    return found.pop() if len(found) == 1 else None


def _words(text: str | None) -> str:
    return " ".join(re.findall(r"\w+", (text or "").lower()))


# ---- everybody else --------------------------------------------------------------------------
async def _count(
    c: aiosqlite.Connection, sender: Sender, message_ids: list[str], now: datetime, cfg: Config
) -> None:
    """One line in the next digest: how many, nothing about who or what. The ids are kept as hashes, to count each mail once."""
    async with c.execute("SELECT value FROM hub_state WHERE key=?", (PEOPLE_KEY,)) as cur:
        row = await cur.fetchone()
    state = json.loads(row["value"]) if row else {"slot": "", "n": 0, "seen": []}
    hashes = [_hash(i) for i in message_ids]
    new = [h for h in hashes if h not in state["seen"]]
    if not new:
        return
    at = plan.next_digest(now, cfg.tz)
    same = state["slot"] == iso(at)
    n = (state["n"] if same else 0) + len(new)
    result = await store.upsert(c, Seen(kind="system", aliases=(PEOPLE_ALIAS,), seen_at=now), now)
    assert result.item_id is not None  # never closed, so never purged
    if same:
        old = push_id(result.item_id, "digest", 1, f"{state['slot']}/{state['n']}")
        await store.cancel_queued(c, result.item_id, now, "recounted", push_id=old)
    text = f"{n} new mail{'s' if n > 1 else ''} from people not on your lists"
    line = Notice("digest", f"{iso(at)}/{n}", text, "digest", False, at, at + plan.KEEP)
    await sender.put(c, result.item_id, line, now)
    value = json.dumps({"slot": iso(at), "n": n, "seen": [*state["seen"], *new][-2000:]})
    await c.execute(
        "INSERT INTO hub_state(key, value, updated_at, updated_by) VALUES (?,?,?,'collectors')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (PEOPLE_KEY, value, iso(now)),
    )
