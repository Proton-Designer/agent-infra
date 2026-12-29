"""The days a sentence of his names, so that a start or end date an agent sends along can be held against his words.

No model and no guessing at a single day: "in March" is the whole month, "next week" the whole week. A date that is written in
a way not known here counts as not named, and the caller then does not take the agent's word for it (`check`)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo

_MONTHS = ("january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
           "november", "december")  # fmt: skip
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_NUMBERS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
            "nine": 9, "ten": 10, "couple of": 2}  # fmt: skip
_MONTH = rf"(?P<m>{'|'.join(m if m == 'may' else f'{m[:3]}(?:{m[3:]}|t)?' for m in _MONTHS)})\b\.?"
_N = rf"(?P<n>\d{{1,3}}|{'|'.join(_NUMBERS)})"
_DAY = r"(?P<d>\d{1,2})(?:st|nd|rd|th)?\b"
_TO = r"(?:\s*(?:-|–|to)\s*(?P<d2>\d{1,2})(?:st|nd|rd|th)?\b)?"
_YEAR = r"(?:,?\s+(?P<y>\d{4})\b)?"
_FIND = re.compile(
    rf"\b(?:(?P<iso>\d{{4}}-\d\d-\d\d)|{_MONTH}\s+{_DAY}{_TO}{_YEAR}|"
    rf"{_DAY.replace('<d>', '<e>')}{_TO.replace('<d2>', '<e2>')}\s+(?:of\s+)?{_MONTH.replace('<m>', '<em>')}{_YEAR.replace('<y>', '<ey>')}|"
    r"(?P<sm>\d{1,2})/(?P<sd>\d{1,2})(?:/(?P<sy>\d{4}|\d\d))?\b|"
    rf"(?:in|on|by|since|from|until|till|til|through|to|last|next|this|early|late|mid|end of)\s+{_MONTH.replace('<m>', '<om>')}{_YEAR.replace('<y>', '<oy>')}|"
    rf"(?:for|in)\s+(?:the\s+next\s+)?{_N}\s+(?P<unit>day|week|month|year)s?\b|"
    rf"{_N.replace('<n>', '<an>')}\s+(?P<aunit>day|week|month|year)s?\s+ago\b|"
    r"(?P<rel>last|next|this)\s+(?P<span>week|month|year|weekend)\b|"
    rf"(?P<wl>last\s+)?(?P<w>{'|'.join(_DAYS)})\b|"
    r"(?P<word>today|tonight|tomorrow|yesterday)\b|"
    r"(?:in|since|from|until|till|through)\s+(?P<year>20\d\d)\b|"
    r"the\s+(?P<nth>\d{1,2})(?:st|nd|rd|th)\b)",
    re.I,
)  # fmt: skip
_END = re.compile(r"(?:\b(?:until|till|til|through|thru|to|by|ending|ends|back)|-|–)\s*(?:the\s+|on\s+|end\s+of\s+)*$", re.I)  # fmt: skip
_BEHIND = re.compile(r"\b(?:moved|relocated|joined|started|ended|closed|shut|stopped|was|were|did|since|ago|last|landed|arrived)\b", re.I)  # fmt: skip


@dataclass(frozen=True)
class Named:
    first: date
    last: date
    end: bool  # "until", "to": the day something stops
    likely: bool = True  # of the two days "June 1" may be, the one nearer to when he said it


def _month(name: str) -> int:
    return next(i for i, m in enumerate(_MONTHS, 1) if m.startswith(name[:3].lower()))


def _whole(year: int, month: int) -> tuple[date, date]:
    nxt = date(year + month // 12, month % 12 + 1, 1)
    return date(year, month, 1), nxt - timedelta(days=1)


def _safe(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _add(day: date, n: int, unit: str) -> date:
    return day + timedelta(days=n * {"day": 1, "week": 7, "month": 30, "year": 365}[unit])


def _years(said: date, year: str | None, back: bool | None) -> list[int]:
    """The years a date without one may stand for: the one behind him, the one ahead, or either (`back` None)."""
    if year:
        return [int(year)]
    return [said.year - 1, said.year] if back else [said.year, said.year + 1] if back is False else [said.year - 1, said.year, said.year + 1]  # fmt: skip


def _near(said: date, spans: list[tuple[date, date]], back: bool | None) -> list[tuple[date, date]]:
    """The nearest one in the direction he speaks of."""
    behind = [s for s in spans if s[0] <= said]
    ahead = [s for s in spans if s[1] >= said]
    out = ([max(behind)] if behind and back is not False else []) + ([min(ahead)] if ahead and back is not True else [])  # fmt: skip
    return list(dict.fromkeys(out))


def _spans(m: re.Match[str], said: date, back: bool | None) -> Iterator[tuple[date, date, bool]]:
    """The days one match may mean; the last value is True when it is an end by itself ("July 3-10", "for two weeks")."""
    g = m.groupdict()
    if g["iso"]:
        try:
            d = date.fromisoformat(g["iso"])
        except ValueError:
            return
        yield d, d, False
    elif g["m"] or g["em"] or g["sm"]:
        if g["sm"]:
            month, day, day2 = int(g["sm"]), g["sd"], None
            year = f"20{g['sy']}" if g["sy"] and len(g["sy"]) == 2 else g["sy"]
            if month > 12:
                month, day = int(day), g["sm"]
        else:
            month, day, day2, year = _month(g["m"] or g["em"]), g["d"] or g["e"], g["d2"] or g["e2"], g["y"] or g["ey"]  # fmt: skip
        for which, end in ((day, False), (day2, True)):
            days = [_safe(y, month, int(which)) for y in _years(said, year, back)] if which else []
            whole = [(d, d) for d in days if d]
            for a, b in whole if year else _near(said, whole, back):
                yield a, b, end
    elif g["om"]:
        months = [_whole(y, _month(g["om"])) for y in _years(said, g["oy"], back)]
        for a, b in months if g["oy"] else _near(said, months, back):
            yield a, b, False
    elif g["unit"]:
        n = _NUMBERS.get(g["n"].lower()) or int(g["n"])
        d, slack = _add(said, n, g["unit"]), timedelta(days=g["unit"] != "day" or 1)
        yield d - slack, d + slack, m.group().lower().startswith("for")
    elif g["aunit"]:
        d = _add(said, -(_NUMBERS.get(g["an"].lower()) or int(g["an"])), g["aunit"])
        yield d - timedelta(days=3), d + timedelta(days=3), False
    elif g["span"]:
        step = {"last": -1, "this": 0, "next": 1}[g["rel"].lower()]
        if g["span"].lower() in ("week", "weekend"):
            monday = said - timedelta(days=said.weekday()) + timedelta(days=7 * step)
            yield monday, monday + timedelta(days=6), False
        elif g["span"].lower() == "month":
            at = said.year * 12 + said.month - 1 + step
            yield *_whole(at // 12, at % 12 + 1), False
        else:
            yield date(said.year + step, 1, 1), date(said.year + step, 12, 31), False
    elif g["w"]:
        ahead = (_DAYS.index(g["w"].lower()) - said.weekday()) % 7
        past = back or bool(g["wl"])
        d = said - timedelta(days=(7 - ahead) % 7 or 7) if past else said + timedelta(days=ahead)
        yield d, d, False
    elif g["word"]:
        d = said + timedelta(days={"tomorrow": 1, "yesterday": -1}.get(g["word"].lower(), 0))
        yield d, d, False
    elif g["year"]:
        yield date(int(g["year"]), 1, 1), date(int(g["year"]), 12, 31), False
    elif g["nth"]:
        at = said.year * 12 + said.month - 1
        days = [_safe((at + i) // 12, (at + i) % 12 + 1, int(g["nth"])) for i in (-1, 0, 1)]
        for a, b in _near(said, [(d, d) for d in days if d], back):
            yield a, b, False


def named(text: str, said_at: datetime, tz: tzinfo) -> list[Named]:
    said, out = said_at.astimezone(tz).date(), []
    behind = bool(_BEHIND.search(text))
    for m in _FIND.finditer(text):
        end = bool(_END.search(text[: m.start()])) or bool(
            re.match(r"(?:until|till|til|through|to|by|end of)\b", m.group(), re.I)
        )
        spans = list(_spans(m, said, False if end else True if behind else None))
        for a, b, is_end in spans:
            nearest = min((x for x in spans if x[2] == is_end), key=lambda x: max(x[0] - said, said - x[1]))  # fmt: skip
            out.append(Named(a, b, end or is_end, (a, b) == nearest[:2]))
    return out


def _fits(at: datetime, days: list[Named], tz: tzinfo) -> bool:
    """The day it falls on, where he is or in UTC. An end may also be the midnight after that day."""
    on = {at.astimezone(z).date() for z in (tz, UTC)}
    ends = {(at - timedelta(microseconds=1)).astimezone(z).date() for z in (tz, UTC)}
    return any(n.first <= d <= n.last for n in days for d in (on | ends if n.end else on))


def check(
    quote: str,
    said_at: datetime,
    now: datetime,
    tz: tzinfo,
    start: datetime | None,
    end: datetime | None,
) -> str:
    """What to do with the dates an agent gives with a quote of his.

    keep  they are in the quote (or there are none to keep)
    drop  the quote names no day, and without them the fact holds from now on, just as he said it
    ask   the quote names another day, or leaving the date out would make true today what the agent says is not
    later the quote names a later start and the agent gives none"""
    days = named(quote, said_at, tz)
    ends, starts = [n for n in days if n.end], [n for n in days if not n.end]
    begins = [n.first for n in starts if n.likely]
    later = bool(begins) and min(begins) > said_at.astimezone(tz).date()
    if start is None and end is None:
        return "later" if later else "keep"
    start_ok = start is None or _fits(start, starts, tz)
    # "this week", "on 3 July" say when it ends too, if nothing else does
    end_ok = end is None or _fits(end, ends or [Named(n.first, n.last, True) for n in starts], tz)
    if start_ok and end_ok:
        if start is None and later:
            return "later"
        return "keep"
    if days or (start and start > now) or (end and end <= now):
        return "ask"
    return "drop"
