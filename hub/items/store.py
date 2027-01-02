"""The board's rows: items, their aliases, history and collectors. One item per real thing (a call, a flight, a mail that matters).

Everything here takes the caller's open transaction `c` (`async with db.write() as c`) and `now` (aware UTC). A collector does:

    async with db.write() as c:
        for seen in batch:
            result = await store.upsert(c, seen, now)
            await sender.plan(c, result, now)            # hub/items/sender.py: decides whether Ayman hears of it
        await store.collector_ok(c, "calendar", now, cursor=token)

and after a full listing: `suspects` -> ask the source for each one directly -> `cancel_missing` -> `sender.plan` per result.

  upsert(c, seen, now) -> Result            known alias = same item; two items behind one Seen are merged
  suspects(c, listing) -> [outside_id]      what a FULL listing no longer has
  cancel_missing(c, listing, gone, now)     those of them the source confirmed gone
  attach(c, item_id, aliases, now) -> id    an id learned later (a candidate becomes a real item); may merge
  move(c, item_id, state, by, now)          one allowed state change (MOVES); anything else raises BadMove. Only the hub calls a
                                            thing off, and only Ayman "acted": both silence reminders
  close(c, item_id, outcome, by, now)       done. Reminders of a call stay: an agent must not be able to silence them
  owner_acted(c, item_id, now)              Ayman did it himself: closed, and nothing more is said about it
  owner_undid(c, item_id, now)              he took that back: open again, its reminders are planned afresh
  purge(c, now, tell=sender.idle)           retention
  get(c, item_id) -> Item | None, note(c, item_id, by, what, now)   read one; add a line to its history
  collector_on / collector_off / collector_ok

What outside text (title, place) says never decides anything here, and only the hub's own text to Ayman may carry it."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import aiosqlite

from hub.db.util import new_id

HUB, OWNER = "hub", "ayman"
OWNER_ACTED = "owner_acted"
SOURCES = frozenset(
    {"calendar_event", "ical", "gmail", "message_id", "flight", "meeting", "system", "news"}
)
KINDS = frozenset({"calendar", "flight", "mail", "recording", "forwarded", "report", "system"})
LIVE = ("candidate", "open", "assigned", "owned")
# the ONE table of state changes. closed -> cancelled: a call an agent had dealt with was called off, its reminders must go
MOVES: dict[str, frozenset[str]] = {
    "candidate": frozenset({"open", "closed"}),
    "open": frozenset({"assigned", "closed", "cancelled"}),
    "assigned": frozenset({"assigned", "owned", "open", "closed", "cancelled"}),
    "owned": frozenset({"assigned", "open", "closed", "cancelled"}),
    "closed": frozenset({"open", "cancelled"}),
    "cancelled": frozenset({"open"}),
}
# details whose change matters; every other key in `detail` is only kept
MATERIAL_DETAIL = ("gate", "status")
CANCELLED = "cancelled"  # detail["status"] of a thing its source calls off
RECORDING = "recording"  # detail: when the hub got a recording of this call
_MATERIAL = ("start_at", "end_at", "all_day", "place", *MATERIAL_DETAIL)
_KIND_RANK = {"calendar": 2, "flight": 1}  # which kind wins when two sources describe one thing
CANDIDATE_H, KEEP_DAYS, TOMBSTONE_DAYS = 24, 30, 365
IDLE_DAYS, IDLE = 14, "no action in 14 days"

Alias = tuple[str, str]


def has_recording(item: Item) -> bool:
    """A call's recording, by itself or on the item of its call."""
    return item.kind == "recording" or bool(item.detail.get(RECORDING))


def unverified(kind: str, detail: dict[str, Any]) -> bool:
    """An event somebody else made: who that is and that he said yes stand there as the calendar has them, and can be forged."""
    return kind == "calendar" and bool(detail.get("unverified"))


class BadMove(ValueError):
    """A state change that is not in MOVES."""


@dataclass(frozen=True, kw_only=True)
class Seen:
    """What a source says about one thing. None = this source does not know (never overwrites); "" = known to be empty.

    `seen_at` is when the source made this version (a calendar event's `updated`, a mail's date): what an older version says of a
    field never overwrites what a newer one said of it. A field it leaves out stays as open to change as before.
    `severity` comes from the collector's own rules. No aliases = a candidate: an agent's word, always ordinary."""

    kind: str
    aliases: tuple[Alias, ...]
    seen_at: datetime
    severity: Literal["critical", "ordinary"] = "ordinary"
    area: str | None = None
    title: str | None = None
    start_at: datetime | None = None
    end_at: datetime | None = None
    all_day: bool = False
    place: str | None = None
    # material: gate, status ("cancelled" = called off). Read by plan.py: flight, google_alert (False = Google sends no
    # reminder), unparsed (True = travel mail the hub cannot read)
    detail: dict[str, Any] = field(default_factory=dict)
    outside: bool = False


@dataclass(frozen=True)
class Result:
    item_id: (
        str | None
    )  # None: nothing on the board for it (purged before, or first seen already cancelled)
    created: bool = False
    revived: bool = False
    changed: frozenset[str] = frozenset()  # material only: time, place, gate, status
    was_start: datetime | None = None  # the start before this change


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    severity: str
    state: str
    title: str | None
    start_at: datetime | None
    end_at: datetime | None
    all_day: bool
    place: str | None
    detail: dict[str, Any]
    revision: int
    told_revision: int
    outcome: str | None
    created_at: datetime

    @classmethod
    def of(cls, r: aiosqlite.Row) -> Item:
        return cls(
            id=r["id"],
            kind=r["kind"],
            severity=r["severity"],
            state=r["state"],
            title=r["title"],
            start_at=when(r["start_at"]),
            end_at=when(r["end_at"]),
            all_day=bool(r["all_day"]),
            place=r["place"],
            detail=json.loads(r["detail"]),
            revision=r["revision"],
            told_revision=r["told_revision"],
            outcome=r["outcome"],
            created_at=datetime.fromisoformat(r["created_at"]),
        )


@dataclass(frozen=True, kw_only=True)
class FullListing:
    """Every event of one calendar between `since` and `until`. There is no way to write down a partial one: `complete` has no
    default and anything but True raises, so say it only after the last page came back without an error."""

    calendar_id: str
    since: datetime
    until: datetime
    event_ids: frozenset[str]
    complete: Literal[True]

    def __post_init__(self) -> None:
        if self.complete is not True:
            raise ValueError("an incomplete listing says nothing about what is missing")


# ---- small helpers ---------------------------------------------------------------------------
def iso(d: datetime) -> str:
    if d.tzinfo is None:
        raise ValueError("times are aware (UTC)")
    return d.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def when(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def calendar_alias(calendar_id: str, event_id: str) -> Alias:
    return "calendar_event", f"{calendar_id}|{event_id}"


def ical_alias(uid: str, original_start: datetime) -> Alias:
    """The same event on two calendars, and one date of a series: the start it was first planned for, not the moved one."""
    return "ical", f"{uid}|{iso(original_start)}"


def flight_alias(number: str, local_date: str) -> Alias:
    return "flight", f"{number.upper().replace(' ', '')}|{local_date}"


def _text(text: str) -> str:
    """Half a surrogate pair (a broken mail header, a crafted title) cannot be stored: one would fail its whole batch for ever."""
    return text.encode("utf-8", "replace").decode()


def _json(what: dict[str, Any]) -> str:
    return _text(json.dumps(what, ensure_ascii=False))


def _storable(seen: Seen) -> Seen:
    """As it will read when it comes back from the database, or the same sighting would look like a change each time."""
    return replace(
        seen,
        title=None if seen.title is None else _text(seen.title),
        place=None if seen.place is None else _text(seen.place),
        detail=json.loads(_json(seen.detail)),
    )


def _hash(alias: Alias) -> str:
    return hashlib.sha256(f"{alias[0]}|{alias[1]}".encode()).hexdigest()


async def _one(c: aiosqlite.Connection, sql: str, args: tuple = ()) -> aiosqlite.Row | None:
    async with c.execute(sql, args) as cur:
        return await cur.fetchone()


async def _all(c: aiosqlite.Connection, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
    async with c.execute(sql, args) as cur:
        return list(await cur.fetchall())


async def _set(c: aiosqlite.Connection, item_id: str, now: datetime, **cols: Any) -> None:
    """Fixed column names from this module only."""
    sets = "".join(f"{k}=?, " for k in cols)
    await c.execute(
        f"UPDATE items SET {sets}updated_at=? WHERE id=?",  # noqa: S608
        (*cols.values(), iso(now), item_id),
    )


async def get(c: aiosqlite.Connection, item_id: str) -> Item | None:
    row = await _one(c, "SELECT * FROM items WHERE id=?", (item_id,))
    return Item.of(row) if row else None


async def _need(c: aiosqlite.Connection, item_id: str) -> Item:
    item = await get(c, item_id)
    if item is None:
        raise LookupError(f"no item {item_id}")
    return item


async def note(
    c: aiosqlite.Connection, item_id: str, by: str, what: dict[str, Any], now: datetime
) -> None:
    await c.execute(
        "INSERT INTO item_changes(item_id, at, actor, what) VALUES (?,?,?,?)",
        (item_id, iso(now), by, _json(what)),
    )


# ---- the queue, as far as a change of the item touches it ------------------------------------
async def settle_delivered(c: aiosqlite.Connection, now: datetime) -> None:
    """A row the push service held until `send_at` has gone out by itself, also while the hub was off."""
    await c.execute(
        "UPDATE item_outbox SET state='sent', sent_at=send_at, at_service=0, updated_at=?"
        " WHERE state='scheduled' AND send_at <= ?",
        (iso(now), iso(now)),
    )
    await mark_told(c)


async def mark_told(c: aiosqlite.Connection) -> None:
    told = "(SELECT MAX(o.revision) FROM item_outbox o WHERE o.item_id=items.id AND o.state='sent')"
    await c.execute(f"UPDATE items SET told_revision={told} WHERE told_revision < {told}")  # noqa: S608


async def cancel_queued(
    c: aiosqlite.Connection, item_id: str, now: datetime, why: str, *, push_id: str | None = None
) -> None:
    """Nothing queued for this item goes out any more (or only `push_id`). What the push service holds, or may hold because a
    send was under way, keeps at_service=1 until the sender has withdrawn it there."""
    await settle_delivered(c, now)
    await c.execute(
        "UPDATE item_outbox SET at_service=CASE WHEN state='sending' THEN 1 ELSE at_service END, state='canceled',"
        " last_error=?, updated_at=? WHERE item_id=? AND (? IS NULL OR push_id=?)"
        " AND (state IN ('waiting','sending','scheduled','held') OR (state='shadow' AND send_at > ?))",
        (why, iso(now), item_id, push_id, push_id, iso(now)),
    )


# ---- states ----------------------------------------------------------------------------------
async def move(
    c: aiosqlite.Connection, item_id: str, state: str, by: str, now: datetime, **more: Any
) -> None:
    item = await _need(c, item_id)
    if state not in MOVES.get(item.state, ()):
        raise BadMove(f"{item.state} -> {state}")
    if (state == CANCELLED and by != HUB) or (more.get("outcome") == OWNER_ACTED and by != OWNER):
        raise BadMove(f"{by} may not silence an item")
    if state == "open":  # a fresh start: nobody owns it, nothing has come of it
        more = {"outcome": None, "owner_id": None, "accept_by": None, "finish_by": None, **more}
    more["closed_at"] = iso(now) if state in ("closed", CANCELLED) else None
    await _set(c, item_id, now, state=state, **more)
    await note(c, item_id, by, {"state": [item.state, state]}, now)


async def close(
    c: aiosqlite.Connection, item_id: str, outcome: str, by: str, now: datetime
) -> None:
    await move(c, item_id, "closed", by, now, outcome=outcome)


async def owner_acted(c: aiosqlite.Connection, item_id: str, now: datetime) -> None:
    item = await _need(c, item_id)
    if item.state in ("closed", CANCELLED):
        await _set(c, item_id, now, outcome=OWNER_ACTED)
    else:
        await close(c, item_id, OWNER_ACTED, OWNER, now)
    await cancel_queued(c, item_id, now, OWNER_ACTED)


async def owner_undid(c: aiosqlite.Connection, item_id: str, now: datetime) -> None:
    """He took that back (declined, then accepted). A new revision, or the reminders cancelled then would stay cancelled."""
    await _new_revision(c, await _need(c, item_id), [], {}, now)
    await move(c, item_id, "open", "ayman", now)


# ---- upsert ----------------------------------------------------------------------------------
def _checked(aliases: Iterable[Alias]) -> list[Alias]:
    out = list(dict.fromkeys((source, _text(outside_id)) for source, outside_id in aliases))
    for source, outside_id in out:
        if source not in SOURCES or not outside_id:
            raise ValueError(f"bad alias source {source!r}")
    return out


async def _items_of(c: aiosqlite.Connection, aliases: list[Alias]) -> list[str]:
    """The items these aliases point at, oldest first."""
    found: dict[str, str] = {}
    for alias in aliases:
        row = await _one(
            c,
            "SELECT i.id, i.created_at FROM item_aliases a JOIN items i ON i.id=a.item_id"
            " WHERE a.source=? AND a.outside_id=?",
            alias,
        )
        if row:
            found[row["id"]] = row["created_at"]
    return sorted(found, key=lambda i: (found[i], i))


async def _same_thing(c: aiosqlite.Connection, item_id: str, aliases: list[Alias]) -> bool:
    """All dates of a weekly call share one meeting link. An item known by that link alone is another thing when it is another
    event of the same calendar, or another date of the same series."""
    theirs = {
        (r["source"], r["outside_id"])
        for r in await _all(
            c, "SELECT source, outside_id FROM item_aliases WHERE item_id=?", (item_id,)
        )
    }
    if any(a in theirs and a[0] != "meeting" for a in aliases):
        return True
    series = {(s, i.rpartition("|")[0]) for s, i in theirs if s in ("calendar_event", "ical")}
    return not any((s, i.rpartition("|")[0]) in series for s, i in aliases)


async def _tombstoned(c: aiosqlite.Connection, aliases: list[Alias]) -> bool:
    for alias in aliases:
        if await _one(c, "SELECT 1 FROM item_tombstones WHERE key_hash=?", (_hash(alias),)):
            return True
    return False


async def _attach(c: aiosqlite.Connection, item_id: str, aliases: list[Alias]) -> None:
    """After a merge every known alias already points here."""
    for source, outside_id in aliases:
        await c.execute(
            "INSERT OR IGNORE INTO item_aliases(source, outside_id, item_id) VALUES (?,?,?)",
            (source, outside_id, item_id),
        )


async def upsert(c: aiosqlite.Connection, seen: Seen, now: datetime) -> Result:
    if seen.kind not in KINDS:
        raise ValueError(f"unknown kind {seen.kind!r}")
    seen, aliases = _storable(seen), _checked(seen.aliases)
    ids = [i for i in await _items_of(c, aliases) if await _same_thing(c, i, aliases)]
    off = seen.detail.get("status") == CANCELLED
    if not ids:
        if off or await _tombstoned(c, aliases):
            return Result(None)
        return Result(await _create(c, seen, aliases, now), created=True)
    item_id = ids[0]
    for other in ids[1:]:
        await _merge(c, item_id, other, now)
    await _attach(c, item_id, aliases)
    if seen.outside:  # one source saying so is enough, and none can take it back
        await c.execute("UPDATE items SET outside=1 WHERE id=?", (item_id,))
    item = await _need(c, item_id)
    if off:
        as_of = item.detail.get("as_of", {})
        if iso(seen.seen_at) < max((as_of[k] for k in _MATERIAL if k in as_of), default=""):
            return Result(item_id)
        gone = [a[1] for a in aliases if a[0] == "calendar_event"]
        return await _call_off(c, item, gone, now, at=iso(seen.seen_at)) or Result(item_id)
    result = await _apply(c, item, seen, aliases, now)
    if not item.detail.get("reported"):
        return result
    # an agent spoke of it before the hub read it (hub/owners): for the hub's own rules this is the first sighting
    await c.execute(
        "UPDATE items SET kind=?, area=COALESCE(area, ?),"
        " detail=json_remove(detail, '$.reported', '$.as_of.reported') WHERE id=?",
        (seen.kind, seen.area, item_id),
    )
    return replace(result, created=not result.changed)


async def _create(c: aiosqlite.Connection, seen: Seen, aliases: list[Alias], now: datetime) -> str:
    item_id, at = new_id(), iso(seen.seen_at)
    said = {k for k in ("start_at", "end_at", "place", "title") if getattr(seen, k) is not None}
    said |= {k for k, v in seen.detail.items() if v is not None} | (
        {"all_day"} if seen.start_at else set()
    )
    await c.execute(
        "INSERT INTO items(id, kind, area, severity, state, title, start_at, end_at, all_day, place, detail, outside,"
        " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            item_id,
            seen.kind,
            seen.area,
            seen.severity if aliases else "ordinary",
            "open" if aliases else "candidate",
            seen.title,
            iso(seen.start_at) if seen.start_at else None,
            iso(seen.end_at) if seen.end_at else None,
            int(seen.all_day),
            seen.place,
            # a candidate's fields have no date: whatever a source says of them later is newer
            _json({**seen.detail, "as_of": dict.fromkeys(sorted(said) if aliases else (), at)}),
            int(seen.outside),
            iso(now),
            iso(now),
        ),
    )
    await _attach(c, item_id, aliases)
    await note(c, item_id, HUB, {"created": seen.kind}, now)
    return item_id


async def _apply(
    c: aiosqlite.Connection,
    item: Item,
    seen: Seen,
    aliases: list[Alias],
    now: datetime,
) -> Result:
    """One live sighting of a known item. A blank is filled in silently; a value that differs from a known one is a change."""
    cols: dict[str, Any] = {}
    history: dict[str, list[Any]] = {}
    changed: set[str] = set()
    detail = dict(item.detail)
    at, as_of = iso(seen.seen_at), dict(detail.get("as_of", {}))
    # what was said before the thing was called off does not bring it back
    called_off = as_of.get("status", "") if detail.get("status") == CANCELLED else ""

    def differs(name: str, old: Any, new: Any, what: str | None) -> bool:
        """Is `new` to be written? Notes the change if it is a material one."""
        if new is None or at < max(as_of.get(name, ""), called_off if old is not None else ""):
            return False
        as_of[name] = at
        if new == old:
            return False
        if old is not None and what:
            changed.add(what)
            history[name] = [old, new]
        return True

    for name, old, new in (
        ("start_at", item.start_at, seen.start_at),
        ("end_at", item.end_at, seen.end_at),
    ):
        old, new = (iso(t) if t else None for t in (old, new))
        if differs(name, old, new, "time"):
            cols[name] = new
    known_day = item.all_day if item.start_at else None
    if seen.start_at and differs("all_day", known_day, seen.all_day, "time"):
        cols["all_day"] = int(seen.all_day)
    if differs("place", item.place, seen.place, "place"):
        cols["place"] = seen.place
    if differs("title", item.title, seen.title, None):
        cols["title"] = seen.title
    for key, new in seen.detail.items():
        if differs(key, detail.get(key), new, key if key in MATERIAL_DETAIL else None):
            detail[key] = new

    # back after it was gone: a calendar has it (again, or it was moved to that one), or its source says so in as many words
    here = {a[1] for a in aliases if a[0] == "calendar_event"}
    was_gone = detail.pop("gone", [])
    gone = [g for g in was_gone if g not in here]
    back = item.state == CANCELLED and here and was_gone and detail.get("status") != CANCELLED
    if gone:
        detail["gone"] = gone
    if back:
        changed.add("status")
    if as_of:
        detail["as_of"] = as_of
    if detail != item.detail:
        cols["detail"] = _json(detail)
    if seen.severity == "critical" and item.severity != "critical":
        cols["severity"] = (
            "critical"  # one source's rule is enough; another source not knowing it never lowers it
        )
    if _KIND_RANK.get(seen.kind, 0) > _KIND_RANK.get(item.kind, 0):
        cols["kind"] = seen.kind
    if cols:
        await _set(c, item.id, now, **cols)
    if not changed:
        return Result(item.id)
    revived = item.state in ("closed", CANCELLED)
    await _new_revision(c, item, sorted(changed), history, now)
    if revived:
        await move(c, item.id, "open", HUB, now)
    return Result(item.id, revived=revived, changed=frozenset(changed), was_start=item.start_at)


async def _new_revision(
    c: aiosqlite.Connection,
    item: Item,
    changed: list[str],
    history: dict[str, list[Any]],
    now: datetime,
) -> None:
    await cancel_queued(c, item.id, now, "superseded")
    await _set(c, item.id, now, revision=item.revision + 1)
    await note(c, item.id, HUB, {"revision": item.revision + 1, "changed": changed, **history}, now)


# ---- gone from its source --------------------------------------------------------------------
async def _call_off(
    c: aiosqlite.Connection,
    item: Item,
    gone_events: list[str],
    now: datetime,
    *,
    at: str = "",
) -> Result | None:
    """The source says it is off (`at`: when it said so). An event that is still on another calendar is not: only that copy is
    gone."""
    if item.state == CANCELLED:
        return None
    detail = dict(item.detail)
    if gone_events:
        gone = sorted({*detail.get("gone", []), *gone_events})
        detail["gone"] = gone
        if await _on_a_calendar(c, item.id, gone):
            if detail != item.detail:
                await _set(c, item.id, now, detail=_json(detail))
            return None
    else:
        detail["status"] = CANCELLED
        detail["as_of"] = {**detail.get("as_of", {}), "status": at}
    await _set(c, item.id, now, detail=_json(detail))
    await _new_revision(c, item, ["status"], {}, now)
    # an outcome Ayman gave it (he acted) stays: he is not told about it again
    await move(c, item.id, CANCELLED, HUB, now)
    return Result(item.id, changed=frozenset({"status"}), was_start=item.start_at)


async def _on_a_calendar(c: aiosqlite.Connection, item_id: str, gone: Collection[str]) -> bool:
    copies = await _all(
        c,
        "SELECT outside_id FROM item_aliases WHERE item_id=? AND source='calendar_event'",
        (item_id,),
    )
    return any(r["outside_id"] not in gone for r in copies)


async def suspects(c: aiosqlite.Connection, listing: FullListing) -> list[str]:
    """Event ids of that calendar the board still counts on, inside the listed window, that the listing does not have. Ask the
    source for each one directly: moved out of the window is not gone."""
    prefix = calendar_alias(listing.calendar_id, "")[1]
    rows = await _all(
        c,
        "SELECT a.outside_id, i.detail FROM item_aliases a JOIN items i ON i.id=a.item_id"
        " WHERE a.source='calendar_event' AND substr(a.outside_id, 1, ?)=? AND i.state != 'cancelled'"
        " AND i.start_at >= ? AND i.start_at < ? ORDER BY i.start_at",
        (len(prefix), prefix, iso(listing.since), iso(listing.until)),
    )
    out = [
        r["outside_id"][len(prefix) :]
        for r in rows
        if r["outside_id"] not in json.loads(r["detail"]).get("gone", [])
    ]
    return [e for e in out if e not in listing.event_ids]


async def cancel_missing(
    c: aiosqlite.Connection, listing: FullListing, gone: Collection[str], now: datetime
) -> list[Result]:
    """`gone`: the suspects the source, asked for each by id, no longer has. An event that is only one of the two stays."""
    out = []
    for event_id in await suspects(c, listing):
        if event_id not in gone:
            continue
        alias = calendar_alias(listing.calendar_id, event_id)
        for item_id in await _items_of(c, [alias]):
            off = await _call_off(c, await _need(c, item_id), [alias[1]], now)
            if off:
                out.append(off)
    return out


# ---- one thing known twice -------------------------------------------------------------------
async def attach(
    c: aiosqlite.Connection, item_id: str, aliases: Iterable[Alias], now: datetime
) -> str:
    """Returns the id of the item that is left: the older one, if an alias was already known, but never a candidate, whose time
    and place are an agent's word."""
    ids = _checked(aliases)
    found = [await _need(c, i) for i in {item_id, *await _items_of(c, ids)}]
    keep, *others = (
        i.id for i in sorted(found, key=lambda i: (i.state == "candidate", i.created_at, i.id))
    )
    for other in others:
        await _merge(c, keep, other, now)
    await _attach(c, keep, ids)
    if (await _need(c, keep)).state == "candidate":
        if await _tombstoned(c, ids):
            await close(c, keep, "old", HUB, now)
        else:
            await move(c, keep, "open", HUB, now)
    return keep


async def _merge(c: aiosqlite.Connection, keep: str, gone: str, now: datetime) -> None:
    """Two items turn out to be one thing: everything of the newer moves to the older, then its row goes."""
    a = await _one(c, "SELECT * FROM items WHERE id=?", (keep,))
    b = await _one(c, "SELECT * FROM items WHERE id=?", (gone,))
    assert a is not None and b is not None  # ids come from item_aliases or were just read
    await settle_delivered(c, now)
    await _merge_outbox(c, a, b, now)
    # the claim that has a result says what was really done: it wins over one that has none yet
    await c.execute(
        "DELETE FROM item_actions WHERE item_id=? AND result IS NULL AND EXISTS(SELECT 1 FROM item_actions o"
        " WHERE o.item_id=? AND o.act=item_actions.act AND o.target=item_actions.target AND o.result IS NOT NULL)",
        (keep, gone),
    )
    await c.execute("UPDATE OR IGNORE item_actions SET item_id=? WHERE item_id=?", (keep, gone))
    both = await _all(c, "SELECT act, target FROM item_actions WHERE item_id=?", (gone,))
    await c.execute("UPDATE item_aliases SET item_id=? WHERE item_id=?", (keep, gone))
    await c.execute("UPDATE item_changes SET item_id=? WHERE item_id=?", (keep, gone))

    cols: dict[str, Any] = {
        k: b[k] for k in ("area", "title", "start_at", "end_at", "place") if a[k] is None
    }
    if a["start_at"] is None:
        cols["all_day"] = b["all_day"]
    da, db_ = json.loads(a["detail"]), json.loads(b["detail"])
    detail = {**db_, **da, "as_of": {**db_.get("as_of", {}), **da.get("as_of", {})}}
    if not (da.get("reported") and db_.get("reported")):  # the hub has read one of the two
        detail.pop("reported", None)
        detail["as_of"].pop("reported", None)
    gone_events = sorted({*da.get("gone", []), *db_.get("gone", [])})
    if gone_events:
        detail["gone"] = gone_events
    # the later word on the status stands; of two at one moment, "cancelled"
    words = [
        (d["as_of"].get("status", ""), d["status"] == CANCELLED, d["status"])
        for d in (da, db_)
        if d.get("status") is not None
    ]
    if words:
        detail["as_of"]["status"], _, detail["status"] = max(words)
    cols["detail"] = _json(detail)
    if b["severity"] == "critical":
        cols["severity"] = "critical"
    if _KIND_RANK.get(b["kind"], 0) > _KIND_RANK.get(a["kind"], 0):
        cols["kind"] = b["kind"]
    cols["outside"] = max(a["outside"], b["outside"])
    if a["owner_id"] is None and b["owner_id"] is not None and a["state"] == "open":
        cols |= {k: b[k] for k in ("owner_id", "accept_by", "finish_by", "state")}
    cols["turn"] = max(a["turn"], b["turn"])
    if a["start_at"] == b["start_at"] and b["told_revision"] >= b["revision"]:
        cols["told_revision"] = a["revision"]
    await _set(c, keep, now, **cols)
    await note(
        c,
        keep,
        HUB,
        {"merged": gone, "state": b["state"], "revision": b["revision"], "owner": b["owner_id"]}
        | ({"claimed_twice": [[r["act"], r["target"]] for r in both]} if both else {}),
        now,
    )
    await c.execute("DELETE FROM items WHERE id=?", (gone,))
    if OWNER_ACTED in (a["outcome"], b["outcome"]):
        await owner_acted(c, keep, now)  # he dealt with one of the two: that was this
    elif (a["state"] == CANCELLED) != (b["state"] == CANCELLED):
        # is it on? What its source says of the status decides; without that, whether a calendar still has it
        on = detail.get("status") != CANCELLED and (
            any(off for _, off, _ in words) or await _on_a_calendar(c, keep, gone_events)
        )
        wrong = ("cancelled",) if on else ("reminder", "change")  # queued for the other answer
        for r in await _all(c, "SELECT push_id, purpose FROM item_outbox WHERE item_id=?", (keep,)):
            if r["purpose"] in wrong:
                await cancel_queued(c, keep, now, "merged", push_id=r["push_id"])
        if on == ((await _need(c, keep)).state == CANCELLED):
            await move(c, keep, "open" if on else CANCELLED, HUB, now)


async def _merge_outbox(
    c: aiosqlite.Connection, a: aiosqlite.Row, b: aiosqlite.Row, now: datetime
) -> None:
    """A notice of the newer item stands for the same notice of the older one when both mean the same time: what was already
    said is not said again. Every other one (one of an earlier revision too, it was about another time) is kept under a slot of
    its own, and withdrawn if it had not gone out."""
    same_time = a["start_at"] == b["start_at"]
    for row in await _all(c, "SELECT * FROM item_outbox WHERE item_id=?", (b["id"],)):
        current = row["revision"] == b["revision"]
        revision = a["revision"] if current else row["revision"]
        twin = await _one(
            c,
            "SELECT push_id, state FROM item_outbox WHERE item_id=? AND purpose=? AND revision=? AND slot=?",
            (a["id"], row["purpose"], revision, row["slot"]),
        )
        if current and same_time and twin is None:
            slot = row["slot"]
        else:
            slot = f"{row['slot']}~{b['id']}"
            if (
                current
                and same_time
                and twin
                and row["state"] == "sent"
                and twin["state"] != "sent"
            ):
                await cancel_queued(c, a["id"], now, "merged", push_id=twin["push_id"])
            await cancel_queued(c, b["id"], now, "merged", push_id=row["push_id"])
        await c.execute(
            "UPDATE item_outbox SET item_id=?, revision=?, slot=? WHERE id=?",
            (a["id"], revision, slot, row["id"]),
        )


# ---- retention -------------------------------------------------------------------------------
Tell = Callable[[aiosqlite.Connection, Item, datetime], Awaitable[None]]


async def purge(c: aiosqlite.Connection, now: datetime, *, tell: Tell | None = None) -> int:
    """Candidates nobody could match after 24 h, and what has been over for 30 days (a call closed long before it happens is not
    over). A thing whose time has passed is over: a day later it is closed, unless somebody owns it (nothing else ever closes a
    call). One without a time is closed when nothing touched it for 14 days, and `tell` (Sender.idle) queues a line about it
    first: without `tell` it stays, nothing is dropped silently. Returns how many items were removed."""
    if tell is not None:
        idle = iso(now - timedelta(days=IDLE_DAYS))
        for r in await _all(
            c,
            "SELECT * FROM items i WHERE state IN ('open','assigned','owned') AND start_at IS NULL AND kind != 'system'"
            " AND updated_at < ? AND NOT EXISTS (SELECT 1 FROM item_changes h WHERE h.item_id=i.id AND h.at >= ?)",
            (idle, idle),
        ):
            await tell(c, Item.of(r), now)
            await close(c, r["id"], IDLE, HUB, now)
    past = iso(now - timedelta(days=1))
    for r in await _all(
        c,
        "SELECT id FROM items WHERE state='open' AND COALESCE(end_at, start_at) < ?",
        (past,),
    ):
        await close(c, r["id"], "past", HUB, now)
    old = iso(now - timedelta(days=KEEP_DAYS))
    rows = await _all(
        c,
        "SELECT id FROM items WHERE (state='candidate' AND created_at < ?)"
        " OR (state IN ('closed','cancelled') AND closed_at < ? AND COALESCE(end_at, start_at, '') < ?"
        " AND kind != 'system')",
        (iso(now - timedelta(hours=CANDIDATE_H)), old, old),
    )
    for r in rows:
        for a in await _all(
            c, "SELECT source, outside_id FROM item_aliases WHERE item_id=?", (r["id"],)
        ):
            await c.execute(
                "INSERT OR REPLACE INTO item_tombstones(key_hash, day) VALUES (?,?)",
                (_hash((a["source"], a["outside_id"])), iso(now)[:10]),
            )
        await c.execute("DELETE FROM items WHERE id=?", (r["id"],))  # its children go with it
    # the hub's own items (digest, collector alarms) stay, closed or not: only their old notices and history go
    await c.execute(
        "DELETE FROM item_outbox WHERE updated_at < ? AND at_service=0"
        " AND state IN ('sent','held','canceled','expired','shadow','failed')"
        " AND item_id IN (SELECT id FROM items WHERE kind='system')",
        (old,),
    )
    await c.execute(
        "DELETE FROM item_changes WHERE at < ? AND item_id IN (SELECT id FROM items WHERE kind='system')",
        (old,),
    )
    await c.execute(
        "DELETE FROM item_tombstones WHERE day < ?",
        (iso(now - timedelta(days=TOMBSTONE_DAYS))[:10],),
    )
    return len(rows)


# ---- collectors ------------------------------------------------------------------------------
async def collector_on(c: aiosqlite.Connection, name: str, now: datetime) -> None:
    """From now on it is expected to succeed. No effect on one that is already on."""
    await c.execute(
        "INSERT INTO collectors(name, on_since) VALUES (?,?) ON CONFLICT(name) DO UPDATE SET"
        " on_since=excluded.on_since, last_ok=NULL WHERE on_since IS NULL",
        (name, iso(now)),
    )


async def collector_off(c: aiosqlite.Connection, name: str) -> None:
    await c.execute(
        "UPDATE collectors SET on_since=NULL, alarm=0, alarm_at=NULL WHERE name=?", (name,)
    )


async def collector_ok(
    c: aiosqlite.Connection, name: str, now: datetime, cursor: str | None = None
) -> None:
    """One complete pass, in the transaction that stored it. The first one moves `on_since` to itself: what it found was there
    before the hub started looking, and is not news. A pass after an alarm clears it, without a push."""
    row = await _one(
        c, "SELECT alarm FROM collectors WHERE name=? AND on_since IS NOT NULL", (name,)
    )
    if row is None:
        return
    await c.execute(
        "UPDATE collectors SET on_since=CASE WHEN last_ok IS NULL THEN ? ELSE on_since END, last_ok=?,"
        " cursor=COALESCE(?, cursor), alarm=0, alarm_at=NULL WHERE name=?",
        (iso(now), iso(now), cursor, name),
    )
    if row["alarm"]:
        for item_id in await _items_of(c, [collector_alias(name)]):
            await cancel_queued(c, item_id, now, "recovered")


def collector_alias(name: str) -> Alias:
    return "system", f"collector:{name}"
