"""Flight number, gate, date, departure time and status out of an airline's text. Pure and strict: two different answers to one
question are no answer (None), and the caller then says "tap to read" instead of guessing. The text itself is never kept."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time

_CODE = r"(?:[A-Z]{2}|[A-Z]\d|\d[A-Z])"
_NUMBER = (
    re.compile(rf"(?i:\bflight)\s*(?i:number|no\.?)?\s*[:#]?\s*({_CODE})[ -]?(\d{{1,4}})(?!\w)"),
    re.compile(rf"\(({_CODE}) ?(\d{{2,4}})\)"),
    re.compile(rf"(?<![\w-])({_CODE})(\d{{3,4}})(?![\w-])"),
)
_NOT_A_FLIGHT = {"AM", "PM"}
# a booking code can look like a flight number
_BOOKING = re.compile(
    r"(?i:confirmation|booking|reservation|reference|record locator|pnr|ticket)"
    r"(?:\s+(?i:code|number|no\.?|reference|is))*\s*[:#]?\s*(?=[A-Z0-9]*\d)[A-Z0-9]{5,14}\b"
)
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = (
    r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sept?(?:ember)?|Oct(?:ober)?"
    r"|Nov(?:ember)?|Dec(?:ember)?|JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)\.?"
)
_DATES = (
    re.compile(r"\b(?P<y>20\d\d)-(?P<n>\d\d)-(?P<d>\d\d)\b"),
    re.compile(
        rf"\b(?P<m>{_MONTH}) (?P<d>\d{{1,2}})(?:st|nd|rd|th)?\b(?!:\d)(?:,? (?P<y>20\d\d)\b)?"
    ),
    re.compile(rf"\b(?P<d>\d{{1,2}}) (?P<m>{_MONTH})(?:,? (?P<y>20\d\d)\b)?(?!\w)"),
)
_G = r"([A-Z]{0,2}\d{1,3}[A-Z]?)(?![\w:])(?!\s*(?i:min))"
_TO = r"\s*(?:->|→|(?i:to))\s*(?i:gate\s+)?"
_GATE_MOVED = re.compile(rf"(?i:\bgate)\b[^.\d]{{0,40}}?(?i:from\s+)?(?i:gate\s+)?{_G}{_TO}{_G}")
_GATE_NOT = re.compile(
    rf"(?i:\barriv\w*\s+(?:at\s+)?(?:gate)\s*:?|\b(?:was|previously|formerly|old)\s*:?\s*(?:gate\s*:?)?)\s*{_G}"
)
_GATE = re.compile(
    rf"(?i:\bgate)\s*(?i:(?:has\s+)?changed?(?:\s+to)?|is\s+now|is|now|number|no\.)?\s*[:#]?\s*{_G}"
)
_GATE_NEW = re.compile(
    r"(?i)\bgate\s+(?:has\s+)?chang|\bnew\s+gate|\bnow\b[^.]{0,30}\bgate|\bgate\s+(?:is\s+)?now"
)
_T = r"(\d{1,2}):(\d{2})(?::\d{2})?(?:\s*([AaPp])\.?[Mm]\b\.?)?(?:\s*\(?(ET|EST|EDT|CT|CST|CDT|MT|MST|MDT|PT|PST|PDT|UTC|GMT)\b\)?)?"
_GAP = r"(?:(?!board|arriv|clos|land)[^.\d]){0,40}?"
_LEAVES = rf"(?i:\b(?:depart\w*|leav(?:es|ing)|delayed\s+(?:to|until)))(?i:{_GAP})"
_TIME_MOVED = re.compile(rf"{_LEAVES}(?i:\bfrom\s+)?{_T}\s*(?:->|→|(?i:to))\s*{_T}")
_TIME_WAS = re.compile(rf"(?i:\b(?:was|originally|previously|formerly|instead\s+of)\s*:?\s*){_T}")
_TIME = re.compile(rf"{_LEAVES}{_T}")
_TIME_NEW = re.compile(
    r"(?i)\b(?:new|now|revised|updated)\b[^.\d]{0,20}\b(?:depart|leav)|\bdepart\w*[^.\d]{0,20}\b(?:now|chang)|\bdelayed\s+(?:to|until)"
)
_STATUS = re.compile(r"(?i)\b(cancell?ed|delayed)\b")
_MAYBE = re.compile(
    r"(?i)\b(?:if|unless|when|whenever|should|would|may|might|could|can|not|no|never|whether|in case)\b|n't\b"
)
_ZONES = {
    "E": "America/New_York",
    "C": "America/Chicago",
    "M": "America/Denver",
    "P": "America/Los_Angeles",
}


@dataclass(frozen=True)
class Trip:
    number: str
    day: date | None = None  # the date of departure, at the airport
    gate: str | None = None
    departs: time | None = None
    tz: str | None = None  # only when the text names one
    status: str | None = None  # cancelled | delayed
    # the text itself calls it a change; with what it was, when it says so
    gate_changed: bool = False
    old_gate: str | None = None
    time_changed: bool = False
    old_departs: time | None = None

    @property
    def says_something(self) -> bool:
        return bool(self.gate or self.departs or self.status)


class _Two(ValueError):
    """Two different answers."""


def _one(found: set) -> object | None:
    if len(found) > 1:
        raise _Two
    return next(iter(found), None)


def flight_number(text: str) -> str | None:
    """The one flight number in it, without leading zeros. None: no number, or two."""
    try:
        return _number(_BOOKING.sub(" ", text))
    except _Two:
        return None


def _number(text: str) -> str | None:
    found = {
        f"{m[1]}{int(m[2])}"
        for shape in _NUMBER
        for m in shape.finditer(text)
        if m[1] not in _NOT_A_FLIGHT and int(m[2])
    }
    return _one(found)  # type: ignore[return-value]


def _dates(text: str, sent: date) -> set[date]:
    found = set()
    for shape in _DATES:
        for m in shape.finditer(text):
            parts = m.groupdict()
            month = int(parts["n"]) if "n" in parts else _MONTHS.index(parts["m"][:3].lower()) + 1
            years = [int(parts["y"])] if parts["y"] else [sent.year - 1, sent.year, sent.year + 1]
            days = []
            for year in years:
                try:
                    days.append(date(year, month, int(parts["d"])))
                except ValueError:  # Feb 30, or Feb 29 of another year
                    continue
            if days:  # no year written: the one nearest to the mail
                found.add(min(days, key=lambda d: abs(d - sent)))
    return found


def _clock(hour: str, minute: str, half: str | None) -> time:
    h, m = int(hour), int(minute)
    if half:
        if not 1 <= h <= 12:
            raise _Two
        h = h % 12 + (12 if half.lower() == "p" else 0)
    elif len(hour) == 1:  # "6:45": morning or evening?
        raise _Two
    if h > 23 or m > 59:
        raise _Two
    return time(h, m)


def _zone(name: str | None) -> str | None:
    if name is None:
        return None
    return "UTC" if name in ("UTC", "GMT") else _ZONES[name[0]]


def parse(text: str, sent: datetime) -> Trip | None:
    """`sent`: the mail's date, for a date written without its year."""
    text = _BOOKING.sub(" ", " ".join(text.split()))
    try:
        number = _number(text)
        if number is None:
            return None
        trip = Trip(number, status=_status(text, number))
        day = _one(_dates(text, sent.date()))
        for shape in (*_DATES, *_NUMBER):  # their digits are no gate and no time
            text = shape.sub(" ", text)
        text, trip = _gate(text, replace(trip, day=day))  # type: ignore[arg-type]
        return _time(text, trip)
    except _Two:
        return None


def _status(text: str, number: str) -> str | None:
    """Only a plain statement that names this flight. "If your flight is cancelled" says nothing; one that does not name the
    flight may be about it or not, so the mail is not understood."""
    found = set()
    for sentence in re.split(r"[.!?;]\s", text):
        words = _STATUS.findall(sentence)
        if not words or _MAYBE.search(sentence):
            continue
        if _number(sentence) != number:
            raise _Two
        found |= {"delayed" if w.lower() == "delayed" else "cancelled" for w in words}
    return _one(found)  # type: ignore[return-value]


def _gate(text: str, trip: Trip) -> tuple[str, Trip]:
    new = bool(_GATE_NEW.search(text))
    moved = {(m[1], m[2]) for m in _GATE_MOVED.finditer(text)}
    text = _GATE_MOVED.sub(" ", text)
    was = {m[1] for m in _GATE_NOT.finditer(text) if not m[0].lower().startswith("arriv")}
    text = _GATE_NOT.sub(" ", text)
    now = {m[1] for m in _GATE.finditer(text)} | {n for _, n in moved}
    text = _GATE.sub(" ", text)
    gate, old = _one(now), _one(was | {o for o, _ in moved})
    return text, replace(
        trip,
        gate=gate,
        old_gate=old if gate else None,
        gate_changed=bool(gate and (new or moved or old)),
    )


def _time(text: str, trip: Trip) -> Trip:
    new = bool(_TIME_NEW.search(text))
    moved = list(_TIME_MOVED.finditer(text))
    was = {_clock(m[1], m[2], m[3]) for m in _TIME_WAS.finditer(text)}
    now = {(_clock(m[5], m[6], m[7]), _zone(m[8])) for m in moved}
    # "from 6:00 to 6:45 PM": the first one has no half of its own
    was |= {_clock(m[1], m[2], m[3] or m[7]) for m in moved}
    text = _TIME_WAS.sub(" ", _TIME_MOVED.sub(" ", text))
    now |= {(_clock(m[1], m[2], m[3]), _zone(m[4])) for m in _TIME.finditer(text)}
    departs = _one({t for t, _ in now})
    zone = _one({z for _, z in now if z})
    old = _one(was)
    return replace(
        trip,
        departs=departs,
        tz=zone,
        old_departs=old if departs else None,
        time_changed=bool(departs and (new or was)),
    )
