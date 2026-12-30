"""His calendar: the last hour to 72 h ahead every 60 s, 30 days ahead every 6 h, always as a full listing.

Nothing is concluded from half an answer: a failed page stops that calendar's pass before anything is written. What the board
counts on and the listing does not have is asked for by its id; only what Google then calls gone or cancelled is called off, and
an event that was merely moved out of the window is stored with its new time.

Not items: what he declined, and the calendar's own blocks (focus time, out of office, working location, birthdays). An event he
declines later is closed as his own act, without a notice; accepted again, it counts again.

For the sorter (hub/sources) a new or changed event is also put on the sort queue: one date of a series that was neither moved
nor renamed counts as the series. With `items=False` the calendar is read for that only.

Critical by the hub's rules only: travel, an organizer on the critical list, and, in an event that is his own or that he said yes
to, a guest on that list or one of his critical words in the title. A stranger's invitation called "Flight AB1234" is not travel."""

from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite

from hub.collectors import ids, rules, travel
from hub.collectors.config import Config
from hub.collectors.google import Google, GoogleError, pages
from hub.db.conn import Database
from hub.items import store
from hub.items.sender import Sender
from hub.items.store import Seen, iso, when
from hub.sources import hand as handing
from hub.sources.hand import Hand

log = logging.getLogger("hub.collectors")

NAME = "calendar"
BACK, NEAR, FAR = timedelta(hours=1), timedelta(hours=72), timedelta(days=30)
FAR_EVERY = timedelta(hours=6)
PAGES = 20  # of 250 events
ASKED = (
    50  # missing events asked for by id in one pass, soonest first; the rest wait for the next one
)
_BLOCKS = frozenset({"focusTime", "outOfOffice", "workingLocation", "birthday"})
_TRIP = re.compile(r"(?i)^\s*(?:flight|train|bus|ferry)\b")
_LINK = re.compile(r"\w+://\S+")

Event = dict[str, Any]


@dataclass(frozen=True)
class Listed:
    key: str  # the calendar's name on the board: never its address
    events: list[Event]
    alert: bool  # does the calendar remind by default?
    listing: store.FullListing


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
    """One pass over every calendar of one account. One that fails does not stop the others; the pass then counts as failed.
    `sender` may be None only with `items=False`."""
    row = await db.fetchone(
        "SELECT on_since, last_ok, cursor FROM collectors WHERE name=?", (name,)
    )
    if row is None or row["on_since"] is None:
        return
    hand = await handing.begin(db, name, cfg)
    if hand is None:
        return
    far_at = when(row["cursor"]) if row["last_ok"] else None
    far = far_at is None or now - far_at >= FAR_EVERY
    lists = await rules.load_lists(db)
    failed: GoogleError | None = None
    for calendar_id in cfg.calendars:
        try:
            until = now + (FAR if far else NEAR)
            await _one(db, sender, google, calendar_id, until, lists, now, cfg, hand, items)
        except GoogleError as e:
            failed = failed or e
    if failed:
        raise failed
    async with db.write() as c:
        if not await handing.stopped(db, hand):
            await store.collector_ok(c, name, now, cursor=iso(now) if far else None)


async def _one(
    db: Database,
    sender: Sender | None,
    google: Google,
    calendar_id: str,
    until: datetime,
    lists: rules.Lists,
    now: datetime,
    cfg: Config,
    hand: Hand,
    items: bool,
) -> None:
    if await handing.stopped(db, hand):  # disconnected: not one calendar more
        return
    got = await _list(google, calendar_id, now - BACK, until)
    # another account's "primary" is another calendar: nothing of one is called off by the other
    if hand.name != NAME:
        key = f"{hand.name}/{got.key}"
        got = replace(got, key=key, listing=replace(got.listing, calendar_id=key))
    if not items:
        async with db.write() as c:
            if not await handing.stopped(db, hand):
                for event in got.events:
                    await _queue(db, c, hand, cfg, got.key, event, lists, now)
        return
    assert sender is not None
    async with db.write() as c:
        missing = (await store.suspects(c, got.listing))[:ASKED]
    gone: list[str] = []
    moved: list[Event] = []
    for event_id in missing:
        if await handing.stopped(db, hand):
            return
        event = await _ask(google, calendar_id, event_id)
        if event is None:
            gone.append(event_id)
        else:
            moved.append(event)
    listing = got.listing
    async with db.write() as c:
        if await handing.stopped(db, hand):
            return
        for event in [*got.events, *moved]:
            await _queue(db, c, hand, cfg, got.key, event, lists, now)
        for event in [*got.events, *moved]:
            try:
                seen = seen_of(event, got.key, got.alert, lists, cfg.tz)
            except (
                KeyError,
                TypeError,
                ValueError,
            ) as e:  # one odd event must not hold up the rest
                log.error("an event could not be read: %s", type(e).__name__)
                continue
            if seen is None:
                continue
            if _declined(event):
                if await _he_declined(c, seen, now):
                    # only this copy is out: the same as if this calendar did not have it
                    gone.append(event["id"])
                    listing = replace(listing, event_ids=listing.event_ids - {event["id"]})
                continue
            for alias in seen.aliases:
                await ids.free_flight(c, alias)
            again = await _declined_before(c, seen)
            result = await store.upsert(c, seen, now)
            if again and result.item_id and not result.revived:
                await store.owner_undid(c, result.item_id, now)
            await sender.plan(c, result, now)
        for result in await store.cancel_missing(c, listing, gone, now):
            await sender.plan(c, result, now)


# ---- for the sorter --------------------------------------------------------------------------
def pointer_of(key: str, event: Event, tz: str) -> tuple[str, str]:
    """(outside id, thread id). The outside id holds a hash of what the event says, so a change is news and a listing is not."""
    start, end = event["start"], event.get("end") or event["start"]
    series = event.get("recurringEventId")
    stays = series and _time(start, tz) == _time(event.get("originalStartTime") or start, tz)
    if stays:  # an ordinary date of a series: the clock time, not the day
        at = _time(start, tz).astimezone(ZoneInfo(_zone(start, tz)))
        times = f"{at:%H:%M} {_time(end, tz) - _time(start, tz)}"
    else:
        times = f"{_time(start, tz).isoformat()} {_time(end, tz).isoformat()}"
    said = "\n".join([str(event.get(k) or "") for k in ("summary", "location", "description")])
    seen = hashlib.sha256(f"{times}\n{said}".encode("utf-8", "replace")).hexdigest()[:16]
    return f"{key}/{series if stays else event['id']}@{seen}", f"{key}/{series or event['id']}"


async def _queue(
    db: Database,
    c: aiosqlite.Connection,
    hand: Hand,
    cfg: Config,
    key: str,
    event: Event,
    lists: rules.Lists,
    now: datetime,
) -> None:
    try:
        if event.get("eventType") in _BLOCKS or "start" not in event or _declined(event):
            return
        changed = when(event.get("updated"))
        if changed is None:
            return
        outside_id, thread_id = pointer_of(key, event, cfg.tz)
    except (KeyError, TypeError, ValueError) as e:
        log.error("an event could not be read: %s", type(e).__name__)
        return
    await handing.put(db, c, hand, cfg, outside_id, thread_id, changed, now)


# ---- asking ----------------------------------------------------------------------------------
async def _list(google: Google, calendar_id: str, since: datetime, until: datetime) -> Listed:
    got, whole = await pages(lambda p: google.events(calendar_id, since, until, p), PAGES)
    if not whole:
        raise GoogleError("transient", "too_many_pages")
    events = [e for page in got for e in page.get("items", []) if e.get("status") != "cancelled"]
    # an address is not written into the board's tables
    key = calendar_id
    if "@" in calendar_id:
        key = "c" + hashlib.sha256(calendar_id.encode()).hexdigest()[:16]
    listing = store.FullListing(
        calendar_id=key,
        since=since,
        until=until,
        event_ids=frozenset(e["id"] for e in events),
        complete=True,
    )
    return Listed(key, events, _pops_up(got[0].get("defaultReminders", [])), listing)


async def _ask(google: Google, calendar_id: str, event_id: str) -> Event | None:
    try:
        event = await google.event(calendar_id, event_id)
    except GoogleError as e:
        if e.kind == "gone":
            return None
        raise
    # a single event turned into a series: its dates are events of their own now
    return None if event.get("status") == "cancelled" or event.get("recurrence") else event


# ---- one event -------------------------------------------------------------------------------
def _pops_up(reminders: list[dict[str, Any]]) -> bool:
    return any(r.get("method") == "popup" for r in reminders)


def _declined(event: Event) -> bool:
    return any(
        a.get("self") and a.get("responseStatus") == "declined" for a in event.get("attendees", [])
    )


def _his(event: Event) -> bool:
    """Made by him, or he said yes or maybe. Title and guests of any other invitation are the inviter's words alone."""
    return (event.get("organizer") or {}).get("self", False) or any(
        a.get("self") and a.get("responseStatus") in ("accepted", "tentative")
        for a in event.get("attendees", [])
    )


def _time(at: dict[str, Any], tz: str) -> datetime:
    """A whole day has no zone of its own: it starts at midnight in his."""
    if "date" in at:
        return datetime.fromisoformat(at["date"]).replace(tzinfo=ZoneInfo(tz)).astimezone(UTC)
    t = datetime.fromisoformat(at["dateTime"])
    return (t if t.tzinfo else t.replace(tzinfo=ZoneInfo(at.get("timeZone") or tz))).astimezone(UTC)


def _zone(at: dict[str, Any], tz: str) -> str:
    try:
        return ZoneInfo(at.get("timeZone") or tz).key
    except (ZoneInfoNotFoundError, ValueError):
        return tz


def _room(event: Event) -> str | None:
    conference = str((event.get("conferenceData") or {}).get("conferenceId") or "")
    texts = (conference, event.get("hangoutLink"), event.get("location"), event.get("description"))
    find: Callable[[str], str | None] = ids.room_id
    digits = re.sub(r"[ -]", "", conference)
    if digits.isdigit():
        return digits
    return next((room for t in texts if t and (room := find(t))), None)


def seen_of(
    event: Event, key: str, default_alert: bool, lists: rules.Lists, tz: str
) -> Seen | None:
    if event.get("eventType") in _BLOCKS or "start" not in event:
        return None
    start = _time(event["start"], tz)
    planned = _time(event.get("originalStartTime") or event["start"], tz)
    uid = event.get("iCalUID") or event["id"]
    title = " ".join((event.get("summary") or "").split())
    aliases = [
        store.calendar_alias(key, event["id"]),
        *ids.ical_aliases(uid, planned, single="recurringEventId" not in event),
    ]
    if room := _room(event):
        aliases.append(ids.meeting_alias(room, uid, planned))
    reminders: Event = event.get("reminders") or {"useDefault": True}
    detail: dict[str, Any] = {
        "google_alert": default_alert
        if reminders.get("useDefault")
        else _pops_up(reminders.get("overrides", [])),
        "declined": False,
    }

    organizer = event.get("organizer") or {}
    own = organizer.get("self", False) or event.get("eventType") == "fromGmail"
    number = travel.flight_number(title) if own else None
    trip = own and bool(_TRIP.match(title) or number)
    if number and _TRIP.match(title):
        zone = _zone(event["start"], tz)
        day = start.astimezone(ZoneInfo(zone)).date()
        aliases.append(store.flight_alias(number, day.isoformat()))
        detail |= {"flight": number, "tz": zone}
    who = [organizer, *(a for a in event.get("attendees", []) if not a.get("self"))]
    critical = (
        trip
        or rules.on_list(organizer.get("email") or "", lists.critical)
        or _his(event)
        and (
            any(rules.on_list(p.get("email") or "", lists.critical) for p in who)
            or any(re.search(rf"(?i)(?<!\w){re.escape(w)}(?!\w)", title) for w in lists.words)
        )
    )
    # one calendar saying so is enough: his copy on another one may be an invitation without an answer
    detail["his"] = own or _his(event) or None
    # for whoever deals with it (hub/owners): nothing here can prove the organizer or the answer. False, not None: it may change
    detail["unverified"] = not organizer.get("self", False)
    detail["stranger"] = not (
        detail["his"] or rules.on_list(organizer.get("email") or "", lists.critical | lists.named)
    )
    severity: Literal["critical", "ordinary"] = "critical" if critical else "ordinary"
    return Seen(
        kind="calendar",
        aliases=tuple(aliases),
        seen_at=when(event.get("updated")) or ids.ONCE,
        severity=severity,
        title=title[:200] or None,
        start_at=start,
        end_at=_time(event["end"], tz) if "end" in event else None,
        all_day="date" in event["start"],
        # a link can hold a password, and a push shows the place
        place=" ".join(_LINK.sub(" ", event.get("location") or "").split())[:200],
        detail=detail,
        outside=not organizer.get("self", False),
    )


# ---- declined --------------------------------------------------------------------------------
async def _declined_before(c: aiosqlite.Connection, seen: Seen) -> bool:
    item = await ids.item_of(c, seen.aliases[0])
    return bool(
        item
        and item.detail.get("declined")
        and item.state == "closed"
        and item.outcome == store.OWNER_ACTED
        and iso(seen.seen_at) >= item.detail.get("as_of", {}).get("declined", "")
    )


async def _he_declined(c: aiosqlite.Connection, seen: Seen, now: datetime) -> bool:
    """Never an item. One that was on the board is over by his own doing, unless he keeps it on another
    calendar (True)."""
    item = await ids.item_of(c, seen.aliases[0])
    if item is None or item.detail.get("declined") or item.state == store.CANCELLED:
        return False
    async with c.execute(
        "SELECT outside_id FROM item_aliases WHERE item_id=? AND source='calendar_event'",
        (item.id,),
    ) as cur:
        copies = {r["outside_id"] async for r in cur}
    if copies - {seen.aliases[0][1], *item.detail.get("gone", [])}:
        return True
    flag = Seen(
        kind="calendar", aliases=seen.aliases[:1], seen_at=seen.seen_at, detail={"declined": True}
    )
    await store.upsert(c, flag, now)
    await store.owner_acted(c, item.id, now)
    return False
