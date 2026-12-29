"""What is said to Ayman about an item, and when. Pure: an item and a time in, notices out; hub/items/sender.py queues them.

  critical call     60 and 15 min before, and any change at once
  ordinary call     nothing, Google reminds him. One notice 30 min before when Google will not: its calendar sends no alert, or
                    it was added less than 30 min before it starts
  change            time or place moved, or called off, while the old or the new start is within 24 h: one notice
  flight            the first sighting is silent; a new gate, time or status is said at once
  all-day event     never a reminder
  from a stranger   a flight only the mail of a sender on none of his lists speaks of, or an invitation of one that he has not
                    answered: never critical, and all strangers together share two pushes a day (hub/items/sender.py)
  mail              somebody on his critical list: at once. A person he named, or a mail he forwarded: a line in the digest
None = nothing is pushed: the item is on the hub screen, that is all.

A push waits for the end of the quiet hours unless it is critical; one that would be useless by then is not made. Every text is
one line the hub writes from fields. Outside words in it (title, place, gate) are cut and cleaned, and it goes to Ayman only.
Each notice also has a `bare` form without any outside word (ADR 0008: a push passes through somebody else's server)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from hub.invisible import is_invisible
from hub.items.store import CANCELLED, IDLE_DAYS, OWNER_ACTED, Item, Result
from hub.messages import attention

NEAR = timedelta(hours=24)  # how far ahead anything is planned or a change matters
SETTLE = timedelta(seconds=90)  # an ordinary change may be followed by its correction
KEEP = timedelta(hours=24)  # how long a notice with no time of its own is worth sending
CRITICAL_SLOTS = (60, 15)  # minutes before the start
GAP_SLOT = 30
TOO_LATE_FOR_60 = timedelta(minutes=15)
DIGEST_HOURS = (8, 18)
TITLE_MAX, PLACE_MAX, GATE_MAX = 60, 40, 12
KIND_WORDS = {
    "calendar": "event",
    "recording": "call recording",
    "forwarded": "forwarded mail",
    "system": "hub notice",
}  # the others are their own word
# all that a bare text takes from outside: a gate that looks like one, and a status that is one of these words
_GATE = re.compile(r"[A-Z]{0,2}[0-9]{1,3}[A-Z]?")
_STATUS = frozenset({"on time", "delayed", "boarding", "diverted", "confirmed", "tentative"})


@dataclass(frozen=True)
class Notice:
    purpose: str  # reminder | change | cancelled | travel | mail | idle | (hub/items/sender.py) alarm, digest
    slot: str
    text: str
    cls: Literal["now", "digest"]
    critical: bool
    send_at: datetime
    expires_at: datetime  # when it stops being useful: never sent after this
    # the same with nothing but the hub's own words, the kind of thing, times and a gate. Left empty (the text holds words of a
    # mail or an agent): the push then says only that there is news about a thing of this kind
    bare: str = ""
    full: str = ""  # his own line on the hub, where it holds more than the push


def reminders(
    item: Item, now: datetime, tz: str, *, told_at: datetime | None, watching_since: datetime | None
) -> list[Notice]:
    """`told_at`: when a change of this revision was or will be told; a slot already past by then would only repeat it.
    `watching_since`: when the hub first knew the whole calendar (None = not yet); what it found then is not newly added."""
    start = item.start_at
    if (
        item.kind != "calendar"
        or item.all_day
        or start is None
        or not now < start <= now + NEAR
        or item.state in ("candidate", CANCELLED)
        or item.outcome == OWNER_ACTED
    ):
        return []
    critical = item.severity == "critical"
    if critical:
        slots = CRITICAL_SLOTS
    elif item.detail.get("google_alert") is False or (
        watching_since is not None
        and item.created_at > watching_since
        and start - item.created_at < timedelta(minutes=GAP_SLOT)
    ):
        slots = (GAP_SLOT,)
    else:
        return []
    out = []
    for i, minutes in enumerate(slots):
        due = start - timedelta(minutes=minutes)
        if minutes == 60 and start - now < TOO_LATE_FOR_60:
            continue
        if told_at is not None and told_at >= due:
            continue
        # once the next slot is due, this one has nothing left to say
        until = start - timedelta(minutes=slots[i + 1]) if i + 1 < len(slots) else start
        out.append(
            Notice(
                "reminder",
                str(minutes),
                _line("", item, tz),
                "now",
                critical,
                max(due, now),
                until,
                bare=_bare("", item, tz),
            )
        )
    return [n for n in map(_out_of_quiet, out) if n]


def from_stranger(kind: str, detail: dict[str, Any]) -> bool:
    """Nothing but the word of somebody he does not know is behind the item."""
    if kind == "flight":
        return not detail.get("vouched")
    return kind == "calendar" and bool(detail.get("stranger")) and not detail.get("his")


def news(item: Item, result: Result, now: datetime, tz: str, *, owed: bool) -> Notice | None:
    """What a new sighting is worth. `owed`: a notice of the revision before was replaced before it went out, so he has not
    heard of that one either."""
    if item.outcome == OWNER_ACTED:
        return None
    if result.created:
        if item.detail.get("unparsed"):
            text = "Travel mail, tap to read"
            return _out_of_quiet(
                Notice("travel", "", text, "now", False, now, now + KEEP, bare=text)
            )
        return _new_mail(item, now, tz) if item.kind in ("mail", "forwarded") else None
    if not result.changed or item.kind not in ("calendar", "flight"):
        return None
    starts = [t for t in (result.was_start, item.start_at) if t is not None and t > now]
    near = any(t <= now + NEAR for t in starts)
    # one that is in the calendar too is a calendar item, and still a flight
    is_flight = item.kind == "flight" or "gate" in result.changed or bool(item.detail.get("flight"))
    if not (near or owed or (is_flight and (starts or item.start_at is None))):
        return None
    if not starts and item.start_at is not None:
        return None  # it is over
    off = item.state == CANCELLED
    # a flight moved weeks ahead does not ring at 3 AM; one with no known time might be today
    critical = item.severity == "critical" or (
        is_flight and (near or not starts) and not from_stranger(item.kind, item.detail)
    )
    # useful until it starts (the new time, or the old one if that is all that is left)
    start = item.start_at if item.start_at is not None and item.start_at > now else None
    end = min(start or max(starts, default=now + KEEP), now + KEEP)
    hurry = critical or is_flight or end - now <= SETTLE
    lead, bare = ("Cancelled: ",) * 2 if off else (_what(item, result), _what(item, result, True))
    return _out_of_quiet(
        Notice(
            "cancelled" if off else "change",
            "",
            _line(lead, item, tz, dated=True),
            "now",
            critical,
            now if hurry else now + SETTLE,
            end,
            bare=_bare(bare, item, tz, dated=True),
        )
    )


def _new_mail(item: Item, now: datetime, tz: str) -> Notice:
    title = clean(item.title or "", TITLE_MAX)
    if item.severity == "critical":
        bare = "Mail from someone on your critical list, on the hub"
        text = f"Mail from someone on your critical list: {title}" if title else bare
        return Notice("mail", "", text, "now", True, now, now + KEEP, bare=bare)
    who = "Forwarded mail" if item.kind == "forwarded" else "Mail from someone on your lists"
    return _in_digest("mail", f"{who}: {title}" if title else who, now, tz)


def idle(item: Item, now: datetime, tz: str) -> Notice:
    """The last word about a thing nobody did anything with."""
    what = clean(item.title or "", TITLE_MAX) or f"a {kind_word(item.kind, item.detail)}"
    return _in_digest("idle", f"Closed, no action in {IDLE_DAYS} days: {what}", now, tz)


def _in_digest(purpose: str, text: str, now: datetime, tz: str) -> Notice:
    at = next_digest(now, tz)
    return Notice(purpose, "", text, "digest", False, at, at + KEEP)


def next_digest(now: datetime, tz: str) -> datetime:
    local = now.astimezone(ZoneInfo(tz))
    for days in (0, 1):
        for hour in DIGEST_HOURS:
            day = local.date() + timedelta(days=days)
            at = datetime(day.year, day.month, day.day, hour, tzinfo=ZoneInfo(tz)).astimezone(UTC)
            if at > now:
                return at
    raise AssertionError("tomorrow has an 8:00")


def _out_of_quiet(n: Notice) -> Notice | None:
    if n.critical:
        return n
    until = attention.quiet_until(n.send_at)
    if until is None:
        return n
    return replace(n, send_at=until) if until < n.expires_at else None


# ---- text ------------------------------------------------------------------------------------
def clean(text: str, limit: int) -> str:
    """Outside text on one line: nothing that hides, reorders or breaks the line."""
    out = "".join(
        " " if unicodedata.category(ch) == "Cc" else ch
        for ch in text
        if not is_invisible(ch) and unicodedata.category(ch) != "Cs"
    )
    out = " ".join(out.split())
    return out if len(out) <= limit else out[: limit - 1].rstrip() + "…"


def kind_word(kind: str, detail: dict[str, Any]) -> str:
    return "flight" if detail.get("flight") else KIND_WORDS.get(kind, kind)


def _what(item: Item, result: Result, bare: bool = False) -> str:
    if result.revived:
        return "Back on: "
    if "gate" in result.changed:
        gate = clean(str(item.detail.get("gate", "")), GATE_MAX)
        return "New gate: " if bare and not _GATE.fullmatch(gate) else f"Gate {gate}: "
    if "status" in result.changed:
        status = clean(str(item.detail.get("status", "")), GATE_MAX).capitalize()
        return "New status: " if bare and status.lower() not in _STATUS else f"{status}: "
    if "time" not in result.changed:
        return "New place: "
    return "Moved: " if result.was_start != item.start_at else "Changed: "


def _bare(lead: str, item: Item, tz: str, dated: bool = False) -> str:
    at = _at(item, tz, dated)
    return f"{lead}{f'{at} ' if at else ''}{kind_word(item.kind, item.detail)}"


def _at(item: Item, tz: str, dated: bool) -> str:
    at = ""
    if item.start_at is not None:
        local = item.start_at.astimezone(ZoneInfo(tz))
        at = f"{local:%a %b} {local.day}" if dated or item.all_day else ""
        if not item.all_day:
            at = f"{at} {int(f'{local:%I}')}:{local:%M %p}".strip()
        else:
            at += ", all day"
    return at


def _line(lead: str, item: Item, tz: str, dated: bool = False) -> str:
    at = _at(item, tz, dated)
    flight = clean(str(item.detail.get("flight") or ""), GATE_MAX)
    name = clean(item.title or "", TITLE_MAX) or (f"flight {flight}" if flight else "an event")
    if flight and flight not in name:
        name = f"flight {flight}, {name}"
    place = clean(item.place or "", PLACE_MAX)
    return f"{lead}{f'{at} ' if at else ''}{name}{f' ({place})' if place else ''}"
