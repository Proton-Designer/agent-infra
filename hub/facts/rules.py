"""Which statement about Ayman wins (Brain + Board, revised). Pure: no database, no clock, no model.

A fact has a KIND, which says who is entitled to set it:
  declared   only he decides it (a venture's status, home, a preference, a permission)
  observed   a system records it (a flight time, a grade)
  agreed     a signed paper sets it (a start date, a rent)
and a SOURCE, which says who said it. RANK is the whole precedence table; 0 = may never set a fact, only leave a claim.

`decide` takes the fact that is current now (or None) and a new statement, and says what to do with the new one. The first
matching step wins, so the order of the steps is part of the rule. Every date is an aware UTC datetime. `said_at` is when the
source SAID it, never when the hub stored it: that is what makes a late import of an old chat harmless."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum


class Kind(StrEnum):
    DECLARED = "declared"
    OBSERVED = "observed"
    AGREED = "agreed"


class Source(StrEnum):
    OWNER = "owner"  # his own authenticated words
    RELAY = "relay"  # an agent passing on his words
    SYSTEM = "system"  # the system that records the thing
    SIGNED = "signed"  # a paper signed by someone else too
    NOTE = "note"  # his own note or document
    GUESS = "guess"  # an agent's inference
    OUTSIDER = "outsider"  # anyone else, whoever relays it


RANK: dict[Kind, dict[Source, int]] = {
    Kind.DECLARED: {
        Source.OWNER: 3, Source.RELAY: 3, Source.SYSTEM: 1, Source.SIGNED: 1,
        Source.NOTE: 1, Source.GUESS: 0, Source.OUTSIDER: 0,
    },
    Kind.OBSERVED: {
        Source.OWNER: 2, Source.RELAY: 1, Source.SYSTEM: 3, Source.SIGNED: 2,
        Source.NOTE: 1, Source.GUESS: 0, Source.OUTSIDER: 0,
    },
    Kind.AGREED: {
        Source.OWNER: 2, Source.RELAY: 1, Source.SYSTEM: 2, Source.SIGNED: 3,
        Source.NOTE: 1, Source.GUESS: 0, Source.OUTSIDER: 0,
    },
}  # fmt: skip


class Category(StrEnum):
    PRIORITY = "priority"
    VENTURE = "venture"
    JOB = "job"
    HOME = "home"
    ROLE = "role"
    PREFERENCE = "preference"
    TEMPORARY = "temporary"  # a trip, a pause until a date: refused without an end date
    PERMISSION = "permission"
    ROUTING = "routing"
    MONEY = "money"
    IDENTITY = "identity"
    OTHER = "other"


# days until a fact is asked about again; None = never by age (a preference changes when he says so; a temporary fact ends)
CHECK_DAYS: dict[Category, int | None] = {
    Category.PRIORITY: 60,
    Category.VENTURE: 90,
    Category.JOB: 90,
    Category.HOME: 180,
    Category.ROLE: 180,
    Category.PREFERENCE: None,
    Category.TEMPORARY: None,
    Category.PERMISSION: 90,
    Category.ROUTING: 90,
    Category.MONEY: 90,
    Category.IDENTITY: 180,
    Category.OTHER: 90,
}
# an agent passing on his words is never enough for these: he is asked
PROTECTED = frozenset({Category.PERMISSION, Category.ROUTING, Category.MONEY, Category.IDENTITY})
ENDED = "ended"


class Mode(StrEnum):
    STATES = "states"
    ASKS = "asks"
    SUPPOSES = "supposes"


class Action(StrEnum):
    IGNORE = "ignore"
    ASK = "ask"  # the current fact stays; one question to him
    CLAIM = "claim"  # kept 30 days with its source, never shown as a fact
    CONFIRM = "confirm"  # same value: its check date is renewed
    HISTORY = "history"  # true once, or already replaced
    SCHEDULE = "schedule"  # becomes current on valid_from
    SET = "set"  # becomes current; what it replaces goes to history
    RECHECK = "recheck"  # read the owning system again before asking anyone


@dataclass(frozen=True)
class Statement:
    kind: Kind
    source: Source
    value: str
    said_at: datetime
    category: Category = Category.OTHER
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    mode: Mode = Mode.STATES
    subject_known: bool = True  # the name matched exactly one known subject

    def __post_init__(self) -> None:
        for name in ("said_at", "valid_from", "valid_to"):
            at = getattr(self, name)
            if at is not None and at.tzinfo is None:
                raise ValueError(f"{name} needs a time zone")
        if self.valid_from and self.valid_to and self.valid_to < self.valid_from:
            raise ValueError("a fact cannot end before it starts")

    @property
    def rank(self) -> int:
        return RANK[self.kind][self.source]


@dataclass(frozen=True)
class Decision:
    action: Action
    why: str
    # CONFIRM only: the same value was said again with an end date by somebody entitled to end it
    ends: datetime | None = field(default=None)


def same(a: str, b: str) -> bool:
    return " ".join(a.split()).casefold() == " ".join(b.split()).casefold()


def needs_owner(new: Statement) -> bool:
    """A relay may never set these: money, permissions, identity, routing, or the end of a venture."""
    return new.source is Source.RELAY and (
        new.category in PROTECTED or (new.category is Category.VENTURE and same(new.value, ENDED))
    )


def over(s: Statement, now: datetime) -> bool:
    return s.valid_to is not None and s.valid_to <= now


def check_by(category: Category, said_at: datetime, value: str = "") -> datetime | None:
    # what has ended does not have to be confirmed every 90 days
    days = None if same(value, ENDED) else CHECK_DAYS[category]
    return None if days is None else said_at + timedelta(days=days)


def decide(current: Statement | None, new: Statement, now: datetime) -> Decision:
    if new.mode is not Mode.STATES:
        return Decision(Action.IGNORE, "not a statement")
    # Before the question about the name: what can never become a fact is never worth a question to him.
    if new.rank == 0:
        return Decision(Action.CLAIM, "this source cannot set a fact")
    if not new.subject_known:
        return Decision(Action.ASK, "unknown or ambiguous name")
    if new.category is Category.TEMPORARY and new.valid_to is None:
        return Decision(Action.ASK, "a temporary fact needs an end date")
    if current is not None and over(current, now):
        current = None  # it ended; the nightly run has not moved it yet
    if needs_owner(new):
        if current is not None and same(new.value, current.value):
            # already known: no question, and a relay does not renew a permission either
            return Decision(Action.IGNORE, "already recorded")
        return Decision(Action.ASK, "only he can say this")
    if current is not None and same(new.value, current.value):
        ends = new.valid_to if new.rank >= current.rank and new.said_at >= current.said_at else None
        return Decision(Action.CONFIRM, "same value", ends)
    if over(new, now):
        return Decision(Action.HISTORY, "it has already ended")
    if new.valid_from is not None and new.valid_from > now:
        return Decision(Action.SCHEDULE, "it starts later")
    if current is None:
        return Decision(Action.SET, "nothing current")
    newer = new.said_at > current.said_at
    if newer and new.rank >= current.rank:
        return Decision(Action.SET, "newer, from a source at least as entitled")
    if not newer and new.rank <= current.rank:
        return Decision(Action.HISTORY, "said before the current fact")
    if new.kind is Kind.OBSERVED:
        return Decision(Action.RECHECK, "the owning system should settle it")
    return Decision(Action.ASK, "it clashes with the current fact")
